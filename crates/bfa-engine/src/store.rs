//! Private state outside the project: frozen snapshots, sessions, attempts.
//!
//! ```text
//! $BFA_HOME (default ~/.bfa)/v1/<project-key>/
//!   lock                      writer lock (reads never wait)
//!   sessions/<id>/
//!     session.json
//!     base/                   private Git repo holding the frozen snapshot
//!     lab/                    checkout used by the native lab
//!     cases/<function>.json   captured replay cases (visible + held out)
//!     attempts/<aN>/
//!       attempt.json
//!       workspace/            checkout the attempt edits
//!       patch.diff            the change, relative to the snapshot
//!       BRIEF.md
//!       evidence/<vN>.json    one per verification
//!       runs/                 fresh checkouts while verifying (removed after)
//!       backup/               original bytes while applied
//! ```
//!
//! The user's project is only ever written by `apply` and `undo`.

use crate::model::{Attempt, Cases, Evidence, Session};
use crate::proc;
use anyhow::{anyhow, bail, Context, Result};
use bfa_core::hash::sha256_hex;
use std::collections::{BTreeMap, BTreeSet};
use std::fs::File;
use std::path::{Component, Path, PathBuf};
use std::process::Command;
use std::time::Duration;

/// Never copied into a snapshot (and never touched by apply). For installed packages, see `Store::furnish`.
const SKIP_DIRS: &[&str] =
    &[".git", ".hg", ".svn", ".bfa", "__pycache__", ".venv", "venv", "node_modules", "target", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "_build"];
const SECRET_NAMES: &[&str] = &[".netrc", ".pypirc", "credentials.json", ".npmrc", "id_rsa", "id_ed25519", "id_ecdsa"];
const SECRET_EXTS: &[&str] = &[".pem", ".key", ".p12", ".pfx"];
/// Build products ignored inside snapshots and checkouts.
pub const IGNORED: &[&str] = &["__pycache__/", "*.pyc", "bfa_native/_build/", ".bfa/", ".pytest_cache/"];

/// Where packages are installed in a project: the file that asks for them, and the folder next to it.
const PACKAGES: &[(&str, &str)] = &[("package.json", "node_modules"), ("composer.json", "vendor"), ("renv.lock", "renv/library"), (".rockspec", "lua_modules")];
/// Files of packages from this size on are programs and libraries, which nothing changes in place: copies share them.
const SHARED: u64 = 1 << 20;

/// Whether this folder holds installed packages.
fn is_packages(dir: &Path) -> bool {
    PACKAGES.iter().any(|(_, folder)| dir.ends_with(folder)) && (!dir.ends_with("vendor") || dir.join("autoload.php").exists())
}

pub fn is_secret(rel: &str) -> bool {
    let name = rel.rsplit('/').next().unwrap_or(rel);
    name.starts_with(".env") || SECRET_NAMES.contains(&name) || SECRET_EXTS.iter().any(|e| name.ends_with(e)) || name.starts_with("id_rsa")
}

pub fn home() -> PathBuf {
    if let Ok(h) = std::env::var("BFA_HOME") {
        return PathBuf::from(h);
    }
    let base = std::env::var("HOME").map(PathBuf::from).unwrap_or_else(|_| std::env::temp_dir());
    base.join(".bfa")
}

/// `p` without symbolic links, also when its last parts do not exist yet.
fn real(p: &Path) -> PathBuf {
    let p = std::path::absolute(p).unwrap_or_else(|_| p.to_path_buf());
    let mut missing = vec![];
    let mut at = p.as_path();
    loop {
        if let Ok(r) = at.canonicalize() {
            return missing.iter().rev().fold(r, |d, name| d.join(name));
        }
        let (Some(up), Some(name)) = (at.parent(), at.file_name()) else { return p };
        missing.push(name);
        at = up;
    }
}

pub struct Store {
    pub root: PathBuf,
    pub dir: PathBuf,
}

/// Held while a command writes state; released on drop.
pub struct Lock {
    _file: File,
}

fn git(dir: &Path, args: &[&str]) -> Result<String> {
    let mut c = Command::new("git");
    c.arg("-C").arg(dir).args(args);
    c.env("GIT_AUTHOR_NAME", "bfa").env("GIT_AUTHOR_EMAIL", "bfa@localhost");
    c.env("GIT_COMMITTER_NAME", "bfa").env("GIT_COMMITTER_EMAIL", "bfa@localhost");
    c.env("GIT_AUTHOR_DATE", "2000-01-01T00:00:00Z").env("GIT_COMMITTER_DATE", "2000-01-01T00:00:00Z");
    c.env("GIT_CONFIG_NOSYSTEM", "1").env("GIT_TERMINAL_PROMPT", "0");
    let out = proc::run(c, Duration::from_secs(300))?;
    if !out.ok() {
        bail!("git {}: {}", args.join(" "), out.tail(5));
    }
    Ok(out.stdout)
}

fn git_bytes(dir: &Path, args: &[&str]) -> Result<Vec<u8>> {
    let out = Command::new("git").arg("-C").arg(dir).args(args).output().context("running git")?;
    if !out.status.success() {
        bail!("git {}: {}", args.join(" "), String::from_utf8_lossy(&out.stderr));
    }
    Ok(out.stdout)
}

fn project_key(root: &Path) -> String {
    let name: String = root
        .file_name()
        .map(|n| n.to_string_lossy().chars().map(|c| if c.is_ascii_alphanumeric() || c == '-' || c == '_' { c } else { '_' }).collect())
        .unwrap_or_else(|| "project".into());
    format!("{name}-{}", &sha256_hex(root.display().to_string().as_bytes())[..10])
}

/// Files to snapshot, relative to `root` with `/` separators: in a Git repository all but what git ignores.
pub fn project_files(root: &Path, exclude: &[String]) -> Result<Vec<String>> {
    let mut files = vec![];
    let in_git = git_bytes(root, &["rev-parse", "--show-toplevel"]).is_ok() && git_bytes(root, &["check-ignore", "-q", "."]).is_err();
    if in_git {
        let out = git_bytes(root, &["ls-files", "-z", "-c", "-o", "--exclude-standard", "--", "."])?;
        for p in out.split(|b| *b == 0).filter(|p| !p.is_empty()) {
            let p = String::from_utf8_lossy(p).trim_end_matches('/').to_string();
            let path = root.join(&p);
            if path.is_file() {
                files.push(p);
            } else if path.join(".git").exists() && !path.is_symlink() {
                // a submodule, or another repository in this one
                files.extend(project_files(&path, &[])?.into_iter().map(|f| format!("{p}/{f}")));
            }
        }
    } else {
        walk(root, root, &mut files)?;
    }
    files.retain(|f| !f.split('/').any(|seg| SKIP_DIRS.contains(&seg)) && !is_secret(f) && !f.ends_with(".pyc") && !exclude.iter().any(|g| glob_match(g, f)));
    files.sort();
    files.dedup();
    Ok(files)
}

fn walk(root: &Path, dir: &Path, out: &mut Vec<String>) -> Result<()> {
    let mut entries: Vec<_> = std::fs::read_dir(dir)?.filter_map(|e| e.ok()).collect();
    entries.sort_by_key(|e| e.file_name());
    for e in entries {
        let name = e.file_name().to_string_lossy().to_string();
        let ft = e.file_type()?;
        if ft.is_symlink() {
            continue;
        }
        if ft.is_dir() {
            if SKIP_DIRS.contains(&name.as_str()) {
                continue;
            }
            walk(root, &e.path(), out)?;
        } else if ft.is_file() {
            let rel = e.path().strip_prefix(root).unwrap().to_string_lossy().replace('\\', "/");
            out.push(rel);
        }
    }
    Ok(())
}

/// Minimal glob: `*` within a segment, `**` across segments.
pub fn glob_match(pat: &str, path: &str) -> bool {
    fn m(p: &[u8], s: &[u8]) -> bool {
        match (p.first(), s.first()) {
            (None, None) => true,
            (Some(b'*'), _) if p.get(1) == Some(&b'*') => {
                let rest = if p.get(2) == Some(&b'/') { &p[3..] } else { &p[2..] };
                (0..=s.len()).any(|i| m(rest, &s[i..]))
            }
            (Some(b'*'), _) => (0..=s.len()).take_while(|&i| i == 0 || s[i - 1] != b'/').any(|i| m(&p[1..], &s[i..])),
            (Some(a), Some(b)) if a == b => m(&p[1..], &s[1..]),
            _ => false,
        }
    }
    m(pat.as_bytes(), path.as_bytes()) || (!pat.contains('*') && path.starts_with(&format!("{}/", pat.trim_end_matches('/'))))
}

impl Store {
    pub fn open(root: &Path) -> Result<Store> {
        let root = root.canonicalize().with_context(|| format!("project root {}", root.display()))?;
        // Programs see the real path of the checkout they run in (macOS: /var is a link to /private/var),
        // and adapters have to recognize the project's files by it.
        let dir = real(&home()).join("v1").join(project_key(&root));
        Ok(Store { root, dir })
    }

    pub fn lock(&self) -> Result<Lock> {
        std::fs::create_dir_all(&self.dir)?;
        let path = self.dir.join("lock");
        let file = File::options().create(true).truncate(false).write(true).open(&path)?;
        match file.try_lock() {
            Ok(()) => Ok(Lock { _file: file }),
            Err(std::fs::TryLockError::WouldBlock) => {
                bail!("another bfa command is changing this project's state; reads (status, history, diff, report) still work")
            }
            Err(std::fs::TryLockError::Error(e)) => Err(anyhow!("locking {}: {e}", path.display())),
        }
    }

    pub fn sessions_dir(&self) -> PathBuf {
        self.dir.join("sessions")
    }

    pub fn session_dir(&self, id: &str) -> PathBuf {
        self.sessions_dir().join(id)
    }

    /// Session ids, oldest first.
    pub fn sessions(&self) -> Vec<String> {
        let mut v: Vec<String> = std::fs::read_dir(self.sessions_dir())
            .map(|r| r.filter_map(|e| e.ok()).filter(|e| e.path().join("session.json").exists()).map(|e| e.file_name().to_string_lossy().to_string()).collect())
            .unwrap_or_default();
        v.sort();
        v
    }

    pub fn resolve_session(&self, id: Option<&str>) -> Result<String> {
        match id {
            Some(id) => {
                if self.session_dir(id).join("session.json").exists() {
                    Ok(id.to_string())
                } else {
                    bail!("no session {id:?} for this project (see `bfa history`)")
                }
            }
            None => self.sessions().pop().ok_or_else(|| anyhow!("no session yet: run `bfa scan` first")),
        }
    }

    pub fn load_session(&self, id: &str) -> Result<Session> {
        let p = self.session_dir(id).join("session.json");
        let s = std::fs::read_to_string(&p).with_context(|| format!("reading {}", p.display()))?;
        serde_json::from_str(&s).with_context(|| format!("parsing {}", p.display()))
    }

    pub fn save_session(&self, s: &Session) -> Result<()> {
        write_json(&self.session_dir(&s.id).join("session.json"), s)
    }

    pub fn base(&self, session: &str) -> PathBuf {
        self.session_dir(session).join("base")
    }

    /// Freeze the project's current files into a new session snapshot.
    pub fn snapshot(&self, exclude: &[String]) -> Result<(String, String, BTreeMap<String, String>)> {
        let files = project_files(&self.root, exclude)?;
        if files.is_empty() {
            bail!("no files to snapshot under {}", self.root.display());
        }
        let stamp = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?;
        let id = format!("s{}-{:03}", stamp.as_secs(), stamp.subsec_millis());
        let dir = self.session_dir(&id);
        let base = dir.join("base");
        std::fs::create_dir_all(&base)?;
        let mut hashes = BTreeMap::new();
        for f in &files {
            let src = self.root.join(f);
            let dst = base.join(f);
            if let Some(p) = dst.parent() {
                std::fs::create_dir_all(p)?;
            }
            let bytes = std::fs::read(&src).with_context(|| format!("reading {}", src.display()))?;
            std::fs::write(&dst, &bytes)?;
            let mode = std::fs::metadata(&src)?.permissions();
            std::fs::set_permissions(&dst, mode)?;
            hashes.insert(f.clone(), sha256_hex(&bytes));
        }
        git(&base, &["init", "-q"])?;
        std::fs::write(base.join(".git/info/exclude"), IGNORED.join("\n") + "\n")?;
        git(&base, &["add", "-A", "-f", "."])?;
        git(&base, &["commit", "-q", "--no-verify", "-m", "bfa snapshot"])?;
        let commit = git(&base, &["rev-parse", "HEAD"])?.trim().to_string();
        Ok((id, commit, hashes))
    }

    /// Hints for a snapshot that does not run, though the project may: what the snapshot lacks.
    pub fn left_out(&self, session: &str) -> String {
        let mut out = String::new();
        let mut names: Vec<String> =
            std::fs::read_dir(&self.root).map(|d| d.flatten().map(|e| e.file_name().to_string_lossy().to_string()).collect()).unwrap_or_default();
        let matters = |n: &str| is_secret(n) || n == ".venv" || !(n.starts_with('.') || n == "__pycache__");
        let packages = self.packages(session);
        names.retain(|n| matters(n) && !self.base(session).join(n).exists() && !packages.contains(&n.into()));
        names.sort();
        if !names.is_empty() {
            let more = if names.len() > 10 { ", …" } else { "" };
            names.truncate(10);
            out = format!(
                "\n\nNot in the snapshot: {}{more} (ignored by git, or packages, build products, empty folders, secrets). \
                 If the program needs them, name them in `[project] needs` (every copy gets them), or let `[checks] build` \
                 make them; for a Python environment, set `[project] python = \".venv/bin/python\"`.",
                names.join(", ")
            );
        }
        if let Some(top) = self.root.ancestors().find(|d| d.join(".git").exists()).filter(|d| *d != self.root) {
            out += &format!(
                "\n\nThe snapshot holds only {}. If the project needs files above it (its workspace, shared build files), \
                 run BFA in the folder that holds them all, here at most {}.",
                self.root.display(),
                top.display()
            );
        }
        out
    }

    /// A fresh detached checkout of the snapshot at `dir`.
    pub fn checkout(&self, session: &str, dir: &Path) -> Result<()> {
        if dir.exists() {
            self.remove_checkout(session, dir)?;
        }
        if let Some(p) = dir.parent() {
            std::fs::create_dir_all(p)?;
        }
        git(&self.base(session), &["worktree", "add", "-q", "--detach", &dir.display().to_string(), "HEAD"])?;
        Ok(())
    }

    /// The session's copy of the project for measuring. `ops::lab` makes it again when it is gone.
    pub fn lab(&self, session: &str) -> PathBuf {
        self.session_dir(session).join("lab")
    }

    /// Removes the copies of all but the newest `keep` sessions. What they found, their attempts and the way back
    /// from an applied one stay.
    pub fn tidy(&self, keep: usize) {
        let names = |d: &Path| -> Vec<String> {
            std::fs::read_dir(d).map(|r| r.flatten().map(|e| e.file_name().to_string_lossy().to_string()).collect()).unwrap_or_default()
        };
        let mut ids = names(&self.sessions_dir());
        ids.sort();
        for id in ids.iter().rev().skip(keep) {
            let dir = self.session_dir(id);
            if !dir.join("session.json").exists() {
                let _ = std::fs::remove_dir_all(&dir); // a scan that ended before it found anything
                continue;
            }
            if self.lab(id).exists() {
                let _ = self.remove_checkout(id, &self.lab(id));
            }
            if dir.join("extras").exists() {
                for (part, attempt) in self.packages(id).iter().flat_map(|p| names(&dir.join("attempts")).into_iter().map(move |a| (p, a))) {
                    let _ = std::fs::remove_dir_all(self.workspace(id, &attempt).join(part));
                }
                let _ = std::fs::remove_dir_all(dir.join("extras"));
            }
        }
    }

    /// Gives a checkout what the program needs besides the snapshot: the packages installed in the project, and what
    /// `[project] needs` names. They are frozen with the snapshot: the session copies them once.
    ///
    /// A checkout gets real folders, not links to the project's own: packages find the program by where they are
    /// (`module-alias`, Composer's autoloader), and would run the project's code instead of the checkout's. The files
    /// of packages are hard links to the session's copy, those in `needs` are copies, since programs write to them.
    pub fn furnish(&self, session: &str, dir: &Path, needs: &[String]) -> Result<()> {
        let base = self.base(session);
        let (extras, fresh) = (self.session_dir(session).join("extras"), self.session_dir(session).join("extras-new"));
        let mut parts: Vec<(PathBuf, bool)> = self.packages(session).into_iter().map(|p| (p, true)).collect();
        for need in needs {
            let path = Path::new(need.trim_end_matches('/'));
            if !path.components().all(|c| matches!(c, Component::Normal(_))) {
                bail!("[project] needs: {need:?} is not a path in the project");
            }
            if !self.root.join(path).exists() && !extras.join(path).exists() {
                bail!("[project] needs: the project has no {need}");
            }
            parts.push((path.into(), false));
        }
        if parts.is_empty() {
            return Ok(());
        }
        // They are no part of a change.
        let exclude = base.join(".git/info/exclude");
        let known = std::fs::read_to_string(&exclude).unwrap_or_default();
        let new: Vec<String> = parts.iter().map(|(p, _)| format!("/{}", p.display())).filter(|l| !known.lines().any(|k| k == l)).collect();
        if !new.is_empty() {
            std::fs::write(&exclude, format!("{known}{}\n", new.join("\n")))?;
        }
        let new: Vec<&(PathBuf, bool)> = parts.iter().filter(|(p, _)| extras.join(p).symlink_metadata().is_err()).collect();
        if !new.is_empty() {
            let _ = std::fs::remove_dir_all(&fresh);
            let has = |place: &Path| base.join(place).exists() || parts.iter().any(|(p, _)| place.starts_with(p));
            let mut files = vec![];
            for (p, packages) in &new {
                let share = if *packages { SHARED } else { u64::MAX };
                lay_out(&self.root.join(p), &fresh.join(p), share, &|at, to| self.leads(at, to, &has), &mut files)?;
            }
            copy_files(&files)?;
            for (p, _) in &new {
                std::fs::create_dir_all(extras.join(p).parent().unwrap_or(&extras))?;
                std::fs::rename(fresh.join(p), extras.join(p))?;
            }
            std::fs::remove_dir_all(&fresh)?;
        }
        let mut files = vec![];
        for (p, packages) in &parts {
            lay_out(&extras.join(p), &dir.join(p), if *packages { 0 } else { u64::MAX }, &|_, to| Some(to.into()), &mut files)?;
        }
        copy_files(&files)
    }

    /// The folders of installed packages (relative to the project) that the snapshot does not have.
    fn packages(&self, session: &str) -> Vec<PathBuf> {
        let base = self.base(session);
        let asked: Vec<String> = PACKAGES.iter().map(|(file, _)| format!("*{file}")).collect();
        let args: Vec<&str> = ["ls-files", "-z", "--"].into_iter().chain(asked.iter().map(String::as_str)).collect();
        let files = git(&base, &args).unwrap_or_default();
        let folder = |f: &str| {
            let (at, name) = f.rsplit_once('/').unwrap_or(("", f));
            let (_, folder) = PACKAGES.iter().find(|(file, _)| name == *file || file.starts_with('.') && name.ends_with(file))?;
            Some(Path::new(at).join(folder))
        };
        let extras = self.session_dir(session).join("extras");
        let installed = |f: &PathBuf| !base.join(f).exists() && [&extras, &self.root].iter().any(|d| d.join(f).is_dir() && is_packages(&d.join(f)));
        let found: BTreeSet<PathBuf> = files.split('\0').filter_map(folder).filter(installed).collect();
        found.into_iter().collect()
    }

    /// Where the link `at` in the project has to lead in a copy of it: to the same place there, or to the project's
    /// own if copies do not have that. `None` when it leads nowhere.
    fn leads(&self, at: &Path, target: &Path, has: &dyn Fn(&Path) -> bool) -> Option<PathBuf> {
        let folder = at.parent()?;
        let (mut full, mut inside) = (folder.to_path_buf(), target.is_relative());
        for c in target.components() {
            match c {
                Component::ParentDir => drop(full.pop()),
                c => full.push(c),
            }
            inside &= full.starts_with(&self.root);
        }
        match full.strip_prefix(&self.root) {
            Ok(place) if has(place) && inside => Some(target.into()),
            Ok(place) if has(place) => {
                let up = folder.strip_prefix(&self.root).ok()?.components().map(|_| "..").collect::<PathBuf>();
                Some(up.join(place))
            }
            _ => full.exists().then_some(full),
        }
    }

    pub fn remove_checkout(&self, session: &str, dir: &Path) -> Result<()> {
        let _ = git(&self.base(session), &["worktree", "remove", "--force", &dir.display().to_string()]);
        if dir.exists() {
            std::fs::remove_dir_all(dir)?;
        }
        let _ = git(&self.base(session), &["worktree", "prune"]);
        Ok(())
    }

    /// Apply a binary patch to a checkout.
    pub fn apply_patch(&self, dir: &Path, patch: &[u8]) -> Result<()> {
        if patch.is_empty() {
            return Ok(());
        }
        let tmp = dir.join(".git-bfa-patch");
        let tmp = if dir.join(".git").is_file() { std::env::temp_dir().join(format!("bfa-{}.diff", sha256_hex(patch))) } else { tmp };
        std::fs::write(&tmp, patch)?;
        let r = git(dir, &["apply", "--binary", "--whitespace=nowarn", &tmp.display().to_string()]);
        let _ = std::fs::remove_file(&tmp);
        r.map(|_| ())
    }

    // ------------------------------------------------------------ attempts
    pub fn attempt_dir(&self, session: &str, attempt: &str) -> PathBuf {
        self.session_dir(session).join("attempts").join(attempt)
    }

    pub fn workspace(&self, session: &str, attempt: &str) -> PathBuf {
        self.attempt_dir(session, attempt).join("workspace")
    }

    pub fn load_attempt(&self, session: &str, attempt: &str) -> Result<Attempt> {
        let p = self.attempt_dir(session, attempt).join("attempt.json");
        let s = std::fs::read_to_string(&p).with_context(|| format!("no attempt {attempt} in session {session}"))?;
        Ok(serde_json::from_str(&s)?)
    }

    pub fn save_attempt(&self, session: &str, a: &Attempt) -> Result<()> {
        write_json(&self.attempt_dir(session, &a.id).join("attempt.json"), a)
    }

    /// Forget an attempt that turned out to change nothing.
    pub fn drop_attempt(&self, s: &mut Session, attempt: &str) -> Result<()> {
        self.remove_checkout(&s.id, &self.workspace(&s.id, attempt))?;
        std::fs::remove_dir_all(self.attempt_dir(&s.id, attempt))?;
        s.attempts.retain(|a| a != attempt);
        self.save_session(s)
    }

    pub fn next_attempt_id(&self, s: &Session) -> String {
        format!("a{}", s.attempts.len() + 1)
    }

    /// The attempt's change as a binary patch against the snapshot, plus the
    /// changed paths. Build products are ignored.
    pub fn draft_patch(&self, session: &str, attempt: &str) -> Result<(Vec<u8>, Vec<String>)> {
        let ws = self.workspace(session, attempt);
        if !ws.exists() {
            bail!("attempt {attempt} has no workspace");
        }
        git(&ws, &["add", "-A", "."])?;
        let patch = git_bytes(&ws, &["diff", "--cached", "--binary", "--no-color", "--no-ext-diff", "HEAD"])?;
        let names = git(&ws, &["diff", "--cached", "--name-only", "-z", "HEAD"])?;
        let changed = names.split('\0').filter(|s| !s.is_empty()).map(str::to_string).collect();
        git(&ws, &["reset", "-q"])?;
        Ok((patch, changed))
    }

    pub fn saved_patch(&self, session: &str, attempt: &str) -> Option<Vec<u8>> {
        std::fs::read(self.attempt_dir(session, attempt).join("patch.diff")).ok()
    }

    /// Changed paths of a patch (relative to the snapshot).
    pub fn patch_paths(&self, session: &str, patch: &[u8]) -> Result<Vec<String>> {
        let tmp = self.session_dir(session).join(format!(".numstat-{}", sha256_hex(patch)));
        std::fs::write(&tmp, patch)?;
        let out = git(&self.base(session), &["apply", "--numstat", "-z", &tmp.display().to_string()]);
        let _ = std::fs::remove_file(&tmp);
        Ok(out?.split('\0').filter_map(|rec| rec.rsplit('\t').next()).map(|s| s.trim().to_string()).filter(|s| !s.is_empty()).collect())
    }

    pub fn save_evidence(&self, session: &str, e: &Evidence) -> Result<()> {
        write_json(&self.attempt_dir(session, &e.attempt).join("evidence").join(format!("{}.json", e.id)), e)
    }

    pub fn load_evidence(&self, session: &str, attempt: &str, id: &str) -> Result<Evidence> {
        let p = self.attempt_dir(session, attempt).join("evidence").join(format!("{id}.json"));
        Ok(serde_json::from_str(&std::fs::read_to_string(&p).with_context(|| format!("reading {}", p.display()))?)?)
    }

    pub fn latest_evidence(&self, session: &str, a: &Attempt) -> Option<Evidence> {
        a.verifications.last().and_then(|v| self.load_evidence(session, &a.id, v).ok())
    }

    // ------------------------------------------------------------ cases
    pub fn save_cases(&self, session: &str, c: &Cases) -> Result<()> {
        write_json(&self.session_dir(session).join("cases").join(format!("{}.json", c.function)), c)
    }

    pub fn load_cases(&self, session: &str, function: &str) -> Option<Cases> {
        let p = self.session_dir(session).join("cases").join(format!("{function}.json"));
        serde_json::from_str(&std::fs::read_to_string(p).ok()?).ok()
    }
}

/// Makes the folders and links of `from` in `to`, where nothing is yet, and lists the files to put there: from, to,
/// and whether both may be one file, as for those of at least `share` bytes. `leads` says where a link has to lead.
fn lay_out(from: &Path, to: &Path, share: u64, leads: &dyn Fn(&Path, &Path) -> Option<PathBuf>, files: &mut Vec<(PathBuf, PathBuf, bool)>) -> Result<()> {
    let meta = from.symlink_metadata().with_context(|| format!("reading {}", from.display()))?;
    if meta.is_dir() {
        std::fs::create_dir_all(to)?;
        for e in std::fs::read_dir(from).with_context(|| format!("reading {}", from.display()))? {
            let name = e?.file_name();
            // What tools remember from other runs.
            if !(from.ends_with("node_modules") && [".cache", ".vite", ".vitest"].iter().any(|c| name == *c)) {
                lay_out(&from.join(&name), &to.join(&name), share, leads, files)?;
            }
        }
        return Ok(());
    }
    if let Some(above) = to.parent() {
        std::fs::create_dir_all(above)?;
    }
    if to.symlink_metadata().is_ok() {
        // the snapshot's
    } else if meta.is_symlink() {
        if let Some(target) = leads(from, &std::fs::read_link(from)?) {
            std::os::unix::fs::symlink(target, to)?;
        }
    } else if meta.is_file() {
        files.push((from.into(), to.into(), meta.len() >= share));
    }
    Ok(())
}

/// Copies files, or links those that may be shared: from, to, may be shared.
fn copy_files(files: &[(PathBuf, PathBuf, bool)]) -> Result<()> {
    let copy = |(from, to, share): &(PathBuf, PathBuf, bool)| -> Result<()> {
        if !share || std::fs::hard_link(from, to).is_err() {
            std::fs::copy(from, to).with_context(|| format!("copying {}", from.display()))?;
        }
        Ok(())
    };
    let threads = std::thread::available_parallelism().map_or(1, |n| n.get()).min(8);
    std::thread::scope(|s| {
        let work: Vec<_> = files.chunks(files.len() / threads + 1).map(|part| s.spawn(move || part.iter().try_for_each(copy))).collect();
        work.into_iter().try_for_each(|w| w.join().expect("copying does not panic"))
    })
}

pub fn write_json<T: serde::Serialize>(path: &Path, v: &T) -> Result<()> {
    if let Some(p) = path.parent() {
        std::fs::create_dir_all(p)?;
    }
    let tmp = path.with_extension("json.tmp");
    std::fs::write(&tmp, serde_json::to_string_pretty(v)?)?;
    std::fs::rename(&tmp, path)?;
    Ok(())
}

/// Hash every regular file under `dir` (skipping build products and installed
/// packages), for detecting undeclared outputs.
pub fn tree_state(dir: &Path) -> BTreeMap<String, (u64, String)> {
    fn rec(root: &Path, d: &Path, out: &mut BTreeMap<String, (u64, String)>) {
        let Ok(rd) = std::fs::read_dir(d) else { return };
        for e in rd.flatten() {
            let name = e.file_name().to_string_lossy().to_string();
            let Ok(ft) = e.file_type() else { continue };
            if ft.is_dir() {
                if [".git", "__pycache__", "_build", ".pytest_cache"].contains(&name.as_str()) || is_packages(&e.path()) {
                    continue;
                }
                rec(root, &e.path(), out);
            } else if ft.is_file() && !name.ends_with(".pyc") && name != ".git" {
                let rel = e.path().strip_prefix(root).unwrap().to_string_lossy().replace('\\', "/");
                let bytes = std::fs::read(e.path()).unwrap_or_default();
                out.insert(rel, (bytes.len() as u64, sha256_hex(&bytes)));
            }
        }
    }
    let mut out = BTreeMap::new();
    rec(dir, dir, &mut out);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn globs() {
        assert!(glob_match("data/*.csv", "data/a.csv"));
        assert!(!glob_match("data/*.csv", "data/x/a.csv"));
        assert!(glob_match("data/**/*.csv", "data/x/a.csv"));
        assert!(glob_match("fixtures", "fixtures/a/b.txt"));
        assert!(!glob_match("fix", "fixtures/a"));
    }

    #[test]
    fn a_snapshot_says_what_it_lacks() {
        let dir = std::env::temp_dir().join(format!("bfa-left-out-{}", std::process::id()));
        let root = dir.join("repo/app");
        for d in ["node_modules/x", ".cache", "src", "vendor"] {
            std::fs::create_dir_all(root.join(d)).unwrap();
        }
        for f in ["src/main.js", ".env", ".editorconfig", "node_modules/x/index.js", "package.json"] {
            std::fs::write(root.join(f), "x").unwrap();
        }
        let store = Store { root: root.clone(), dir: dir.join("state") };
        let (id, _, files) = store.snapshot(&[]).unwrap();
        assert_eq!(files.keys().collect::<Vec<_>>(), [".editorconfig", "package.json", "src/main.js"]);
        assert!(store.left_out(&id).contains("Not in the snapshot: .env, vendor ("), "{}", store.left_out(&id));
        assert!(!store.left_out(&id).contains("holds only"));
        std::fs::create_dir(dir.join("repo/.git")).unwrap();
        assert!(store.left_out(&id).ends_with(&format!("here at most {}.", dir.join("repo").display())));
        std::fs::remove_dir(root.join("vendor")).unwrap();
        std::fs::remove_file(root.join(".env")).unwrap();
        std::fs::create_dir(root.join(".git")).unwrap();
        assert_eq!(store.left_out(&id), "");
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_checkout_gets_the_installed_packages_and_what_the_project_needs() {
        let dir = std::env::temp_dir().join(format!("bfa-packages-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let dir = dir.canonicalize().unwrap();
        let root = dir.join("repo");
        let write = |f: &Path, text: &[u8]| {
            std::fs::create_dir_all(f.parent().unwrap()).unwrap();
            std::fs::write(f, text).unwrap();
        };
        let files = [
            "package.json",
            "src/main.js",
            "node_modules/dep/index.js",
            "node_modules/@maker/dep/index.js",
            "node_modules/.package-lock.json",
            "node_modules/.prisma/client/index.js",
            "node_modules/.pnpm/p@1/node_modules/p/index.js",
            "packages/own/package.json",
            "packages/own/cli.js",
            "packages/own/node_modules/inner/index.js",
            "built/lib.js",
            "web/composer.json",
            "web/vendor/autoload.php",
            "web/vendor/composer/ClassLoader.php",
            "data/big/input.csv",
            "data/other.csv",
            "secret.key",
            "../elsewhere/index.js",
        ];
        for f in files {
            write(&root.join(f), f.as_bytes());
        }
        write(&root.join("node_modules/.cache/tool/state"), b"old");
        write(&root.join("node_modules/dep/dep.node"), &vec![7; SHARED as usize]);
        let elsewhere = dir.join("elsewhere");
        let links = [
            ("node_modules/own", Path::new("../packages/own")),
            ("node_modules/p", Path::new(".pnpm/p@1/node_modules/p")),
            ("node_modules/.bin/own", Path::new("../own/cli.js")),
            ("node_modules/@maker/absolute", &root.join("packages/own")),
            ("node_modules/built", Path::new("../built")),
            ("node_modules/near", Path::new("../../elsewhere")),
            ("node_modules/around", Path::new("../../repo/packages/own")),
            ("node_modules/far", &elsewhere),
            ("node_modules/nowhere", Path::new("../gone")),
        ];
        std::fs::create_dir_all(root.join("node_modules/.bin")).unwrap();
        for (at, to) in &links {
            std::os::unix::fs::symlink(to, root.join(at)).unwrap();
        }
        let store = Store { root: root.clone(), dir: dir.join("state") };
        let (id, _, snapshot) = store.snapshot(&["built".into(), "data".into(), "web/vendor".into()]).unwrap();
        assert_eq!(snapshot.len(), 5, "{:?}", snapshot.keys());
        let copy = store.workspace(&id, "a1");
        store.checkout(&id, &copy).unwrap();
        assert!(!copy.join("node_modules").exists());
        let needs = ["data/big/".to_string(), "secret.key".into(), "package.json".into()];
        store.furnish(&id, &copy, &needs).unwrap();
        for f in files.iter().filter(|f| !["built/lib.js", "data/other.csv", "../elsewhere/index.js"].contains(f)) {
            assert_eq!(std::fs::read_to_string(copy.join(f)).unwrap(), *f);
            // The program is found from where its packages really are.
            assert_eq!(copy.join(f).canonicalize().unwrap(), copy.join(f));
        }
        assert!(!copy.join("data/other.csv").exists() && !copy.join("node_modules/.cache").exists());
        let leads = |at: &str, to: PathBuf| assert_eq!(copy.join(at).canonicalize().ok(), Some(to), "{at}");
        leads("node_modules/own", copy.join("packages/own"));
        leads("node_modules/@maker/absolute", copy.join("packages/own"));
        leads("node_modules/around", copy.join("packages/own"));
        leads("node_modules/.bin/own", copy.join("packages/own/cli.js"));
        leads("node_modules/p", copy.join("node_modules/.pnpm/p@1/node_modules/p"));
        leads("node_modules/built", root.join("built")); // the checkout has none
        leads("node_modules/near", elsewhere.clone());
        leads("node_modules/far", elsewhere.clone());
        assert!(copy.join("node_modules/nowhere").symlink_metadata().is_err());
        let inode = |f: PathBuf| std::os::unix::fs::MetadataExt::ino(&f.metadata().unwrap());
        assert_eq!(inode(copy.join("node_modules/dep/dep.node")), inode(root.join("node_modules/dep/dep.node")));
        let extras = store.session_dir(&id).join("extras");
        assert_eq!(inode(copy.join("node_modules/dep/index.js")), inode(extras.join("node_modules/dep/index.js")));
        assert_ne!(inode(copy.join("data/big/input.csv")), inode(extras.join("data/big/input.csv")));

        // They are frozen like the snapshot.
        for f in ["node_modules/dep/index.js", "data/big/input.csv"] {
            write(&root.join(f), b"later");
        }
        let second = store.lab(&id);
        store.checkout(&id, &second).unwrap();
        store.furnish(&id, &second, &needs).unwrap();
        for f in ["node_modules/dep/index.js", "data/big/input.csv"] {
            assert_eq!(std::fs::read_to_string(second.join(f)).unwrap(), f);
            write(&root.join(f), f.as_bytes());
        }

        // Nothing written there changes the project, nor is it a change, nor an output of the program.
        for f in ["node_modules/dep/index.js", "node_modules/.cache/tool/state", "web/vendor/autoload.php", "data/big/input.csv", "secret.key"] {
            write(&copy.join(f), b"new");
        }
        std::fs::remove_dir_all(copy.join("node_modules/@maker")).unwrap();
        for f in files {
            assert_eq!(std::fs::read_to_string(root.join(f)).unwrap(), f);
        }
        std::fs::write(copy.join("src/main.js"), "changed").unwrap();
        assert_eq!(store.draft_patch(&id, "a1").unwrap().1, ["src/main.js"]);
        let state = tree_state(&copy);
        assert!(state.contains_key("data/big/input.csv") && !state.keys().any(|f| f.contains("node_modules") || f.contains("vendor")));
        assert_eq!(
            store.left_out(&id),
            "\n\nNot in the snapshot: built, data, secret.key (ignored by git, or packages, build products, empty folders, secrets). \
            If the program needs them, name them in `[project] needs` (every copy gets them), or let `[checks] build` make them; \
            for a Python environment, set `[project] python = \".venv/bin/python\"`."
        );

        // Later sessions make the copies go; they are taken again when needed.
        let session = |id: &str| std::fs::write(store.session_dir(id).join("session.json"), "{}").unwrap();
        session(&id);
        store.tidy(1);
        assert!(second.exists() && copy.join("node_modules").exists());
        let (failed, newest) = (store.snapshot(&[]).unwrap().0, store.snapshot(&["data".into()]).unwrap().0);
        session(&newest);
        store.tidy(1);
        assert!(!second.exists() && !extras.exists() && !store.session_dir(&failed).exists() && store.base(&newest).exists());
        assert!(!copy.join("node_modules").exists() && !copy.join("web/vendor").exists());
        assert_eq!(std::fs::read_to_string(copy.join("src/main.js")).unwrap(), "changed");
        store.furnish(&id, &copy, &[]).unwrap();
        assert!(copy.join("node_modules/dep/dep.node").exists());
        store.remove_checkout(&id, &copy).unwrap();
        assert!(!copy.exists() && root.join("node_modules/dep/dep.node").exists() && elsewhere.exists());
        for (need, why) in [("gone", "the project has no gone"), ("../elsewhere", "is not a path in the project"), ("/etc", "is not a path in the project")] {
            store.checkout(&id, &copy).unwrap();
            assert!(format!("{:#}", store.furnish(&id, &copy, &[need.into()]).unwrap_err()).contains(why), "{need}");
        }
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_snapshot_leaves_out_what_git_ignores() {
        let dir = std::env::temp_dir().join(format!("bfa-git-files-{}", std::process::id()));
        for (f, text) in [
            (".gitignore", "out/\n*.log\n"),
            ("above.c", ""),
            ("app/main.c", ""),
            ("app/debug.log", ""),
            ("app/out/main.o", ""),
            ("app/sub/.gitignore", "*.o\n"),
            ("app/sub/sub.c", ""),
            ("app/sub/sub.o", ""),
        ] {
            let path = dir.join(f);
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(path, text).unwrap();
        }
        let files = |of: &str| project_files(&dir.join(of), &[]).unwrap();
        assert_eq!(files("app").len(), 6, "no repository: every file");
        git(&dir, &["init", "-q"]).unwrap();
        git(&dir.join("app/sub"), &["init", "-q"]).unwrap();
        assert_eq!(files("app"), ["main.c", "sub/.gitignore", "sub/sub.c"]);
        git(&dir.join("app/sub"), &["add", "."]).unwrap();
        git(&dir.join("app/sub"), &["commit", "-q", "-m", "x"]).unwrap();
        git(&dir, &["add", "app/sub"]).unwrap();
        assert_eq!(files("app"), ["main.c", "sub/.gitignore", "sub/sub.c"], "a submodule");
        assert_eq!(files(""), [".gitignore", "above.c", "app/main.c", "app/sub/.gitignore", "app/sub/sub.c"]);
        assert_eq!(files("app/out"), ["main.o"], "ignored as a whole: taken as it is");
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_path_without_links_even_before_it_exists() {
        let dir = std::env::temp_dir().canonicalize().unwrap().join(format!("bfa-real-{}", std::process::id()));
        std::fs::create_dir_all(dir.join("there")).unwrap();
        std::os::unix::fs::symlink("there", dir.join("link")).unwrap();
        assert_eq!(real(&dir.join("link")), dir.join("there"));
        assert_eq!(real(&dir.join("link/not/yet")), dir.join("there/not/yet"));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn secrets_are_never_snapshotted() {
        assert!(is_secret(".env"));
        assert!(is_secret("conf/.env.local"));
        assert!(is_secret("keys/server.pem"));
        assert!(!is_secret("src/environment.py"));
    }
}
