//! Commands, shared by the CLI and the MCP server.
//!
//! Every command returns a [`Response`]: what happened (`outcome`), a one-line
//! `summary`, structured `data` (with a human `text` rendering), and the
//! `actions` that make sense next, each as an MCP tool call and as argv.

use crate::choose::choose;
use crate::config::{template, Config};
use crate::lab::Lab;
use crate::model::*;
use crate::port;
use crate::proc;
use crate::store::{write_json, Store};
use crate::toolchain::Toolchain;
use crate::verify::{self, decode_case, Replayer};
use anyhow::{anyhow, bail, Context, Result};
use bfa_core::hash::sha256_hex;
use bfa_core::rng::Rng;
use bfa_core::Decision;
use serde::Serialize;
use serde_json::{json, Value as J};
use std::collections::BTreeMap;
use std::fmt::Write as _;
use std::path::{Path, PathBuf};
use std::time::Duration;

pub const SCHEMA: &str = "bfa/1";

#[derive(Clone, Debug, Serialize)]
pub struct NextAction {
    pub title: String,
    /// `read` (changes nothing), `write` (changes BFA state), `project`
    /// (changes the user's files), `runs` (executes project code).
    pub effect: String,
    pub tool: String,
    pub args: J,
    pub argv: Vec<String>,
}

#[derive(Clone, Debug, Serialize)]
pub struct Response {
    pub schema: String,
    pub action: String,
    /// running | ready | needs-input | measured | planned | needs-edit |
    /// inconclusive | rejected | verified | applied | undone
    pub outcome: String,
    pub summary: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub session: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub attempt: Option<String>,
    pub data: J,
    pub actions: Vec<NextAction>,
}

impl Response {
    pub fn new(action: &str, outcome: &str, summary: impl Into<String>) -> Response {
        Response {
            schema: SCHEMA.into(),
            action: action.into(),
            outcome: outcome.into(),
            summary: summary.into(),
            session: None,
            attempt: None,
            data: json!({}),
            actions: vec![],
        }
    }
    pub fn text(&self) -> &str {
        self.data.get("text").and_then(J::as_str).unwrap_or("")
    }
    pub fn with_text(mut self, text: String) -> Response {
        if let J::Object(m) = &mut self.data {
            m.insert("text".into(), J::String(text));
        }
        self
    }

    /// Offers a workspace for an edit of the hottest function, where the scan found nothing that BFA can do itself.
    pub fn act_by_hand(&mut self, s: &Session) {
        if let Some(p) = hottest(s).first() {
            self.act("Prepare a workspace to edit the hottest function by hand", "write", "bfa_prepare", json!({"session": s.id, "focus": p.function}));
        }
    }

    pub fn act(&mut self, title: &str, effect: &str, tool: &str, args: J) {
        let mut argv = vec!["bfa".to_string(), tool.trim_start_matches("bfa_").to_string()];
        if let J::Object(m) = &args {
            for (k, v) in m {
                let flag = format!("--{}", k.replace('_', "-"));
                match v {
                    J::Bool(true) => argv.push(flag),
                    J::Bool(false) | J::Null => {}
                    J::String(s) if k == "function" => argv.push(s.clone()),
                    J::String(s) => argv.extend([flag, s.clone()]),
                    J::Array(a) => {
                        for x in a {
                            argv.extend([flag.clone(), x.as_str().map(str::to_string).unwrap_or_else(|| x.to_string())]);
                        }
                    }
                    other => argv.extend([flag, other.to_string()]),
                }
            }
        }
        self.actions.push(NextAction { title: title.into(), effect: effect.into(), tool: tool.into(), args, argv });
    }
}

/// Command context: the project, its configuration and private state.
pub struct Ctx {
    pub root: PathBuf,
    pub config_path: PathBuf,
    pub store: Store,
    pub log: std::sync::Arc<dyn Fn(&str) + Send + Sync>,
}

impl Ctx {
    pub fn new(root: &Path, config: Option<&Path>, log: std::sync::Arc<dyn Fn(&str) + Send + Sync>) -> Result<Ctx> {
        let store = Store::open(root)?;
        let root = store.root.clone();
        let config_path = config.map(|c| if c.is_absolute() { c.to_path_buf() } else { root.join(c) }).unwrap_or_else(|| root.join("bfa.toml"));
        Ok(Ctx { root, config_path, store, log })
    }

    pub fn cfg(&self) -> Result<Config> {
        if !self.config_path.exists() {
            bail!("no {} — run `bfa init` to create one", self.config_path.display());
        }
        Config::load(&self.config_path)
    }

    fn say(&self, s: &str) {
        (self.log)(s)
    }

    fn session(&self, id: Option<&str>) -> Result<Session> {
        let id = self.store.resolve_session(id)?;
        self.store.load_session(&id)
    }

    fn attempt(&self, s: &Session, id: Option<&str>) -> Result<Attempt> {
        let id = match id {
            Some(a) => a.to_string(),
            None => s.attempts.last().cloned().ok_or_else(|| anyhow!("session {} has no attempts yet (see `bfa plan`)", s.id))?,
        };
        self.store.load_attempt(&s.id, &id)
    }
}

fn shell(argv: &[String]) -> String {
    argv.join(" ")
}

fn pct(x: f64) -> String {
    format!("{:.1}%", x * 100.0)
}

/// Amdahl limit of the workload's command if the function's inclusive time
/// went to zero. It is an estimate: what a profiler that stops at every call
/// takes itself is left out, but not to the last nanosecond.
pub fn est_max(t: &Target) -> f64 {
    let share = t.total_share * (1.0 - t.outside);
    if share >= 1.0 {
        f64::INFINITY
    } else {
        1.0 / (1.0 - share)
    }
}

/// The name in a function id: `c` of `a.b.c`, `A::B#c`, `ns\B::c` and `a.b.c(int)`.
pub fn last_name(id: &str) -> &str {
    let id = id.split('(').next().unwrap_or(id);
    let id = id.rsplit_once('#').filter(|(_, n)| n.bytes().all(|b| b.is_ascii_digit())).map_or(id, |(name, _)| name);
    id.rsplit(['.', '#', ':', '\\']).next().unwrap_or(id)
}

/// `file.ext::function`, for the extensions of the built-in languages.
fn file_and_function(f: &str) -> Option<(&str, &str)> {
    f.split_once("::").filter(|(file, _)| crate::adapter::languages().iter().any(|l| l.reads(file)))
}

/// Accept a function id of the scan, `file.ext::function`, or a bare function
/// name that only one function of the scan has. Another id is returned as it
/// is: the adapter knows what it means (`add_targets`).
pub fn resolve_focus(s: &Session, f: &str) -> Result<String> {
    let targets = || s.targets.iter().map(|t| (&t.function, &t.file));
    let profile = || s.profile.iter().map(|p| (&p.function, &p.file));
    if targets().chain(profile()).any(|(id, _)| id == f) {
        return Ok(f.to_string());
    }
    let (file, name) = file_and_function(f).map_or((None, f), |(file, name)| (Some(file), name));
    let matching = |all: Vec<(&String, &String)>| -> Vec<String> {
        let mut ids: Vec<String> =
            all.into_iter().filter(|(id, at)| last_name(id) == last_name(name) && file.is_none_or(|x| *at == x)).map(|x| x.0.clone()).collect();
        ids.sort();
        ids.dedup();
        ids
    };
    if file.is_some() || last_name(f) == f {
        for ids in [matching(targets().collect()), matching(profile().collect())] {
            match ids.as_slice() {
                [] => {}
                [id] => return Ok(id.clone()),
                _ => bail!("{f:?} may be any of {}", ids.join(", ")),
            }
        }
    }
    match file.and_then(|x| x.strip_suffix(".py")) {
        Some(stem) => Ok(format!("{}.{name}", stem.trim_end_matches("/__init__").replace('/', "."))),
        None => Ok(f.to_string()),
    }
}

/// The adapter's workload parameters for a workload command, if the adapter
/// can run it itself (to profile it and capture calls). Python: `python3
/// script.py args…` or `python3 -m mod args…`; other built-in languages
/// receive the command line and decide.
pub fn workload_entry(language: &str, argv: &[String]) -> Option<J> {
    match crate::adapter::language(language) {
        Some(l) if l.name != "python" => Some(json!({"run": argv})),
        _ => python_entry(argv),
    }
}

/// What `profile` and `capture` are asked for a workload, with the project's build command: a pack that works on a
/// changed copy of the sources builds it first.
fn probe_params(cfg: &Config, w: &crate::config::Workload) -> Option<J> {
    let mut p = workload_entry(&cfg.project.language, &w.run)?;
    if !cfg.checks.build.is_empty() {
        p["build"] = json!(cfg.checks.build);
    }
    Some(p)
}

/// `python3 script.py args…` / `python3 -m mod args…` → adapter workload params.
pub fn python_entry(argv: &[String]) -> Option<J> {
    let first = argv.first()?;
    let base = Path::new(first).file_name()?.to_string_lossy().to_string();
    if !base.starts_with("python") {
        return None;
    }
    let mut i = 1;
    while i < argv.len() && argv[i].starts_with('-') && argv[i] != "-m" {
        i += 1;
    }
    if argv.get(i).map(String::as_str) == Some("-m") {
        return Some(json!({"module": argv.get(i + 1)?, "args": argv[i + 2..].to_vec()}));
    }
    let script = argv.get(i)?;
    script.ends_with(".py").then(|| json!({"script": script, "args": argv[i + 1..].to_vec()}))
}

// ====================================================================== inspect
pub fn inspect(cx: &Ctx) -> Result<Response> {
    let mut t = String::new();
    writeln!(t, "project   {}", cx.root.display())?;
    writeln!(t, "state     {}", cx.store.dir.display())?;
    let cfg = cx.cfg();
    let sessions = cx.store.sessions();
    let mut r = match &cfg {
        Ok(c) => {
            writeln!(t, "config    {} (language {})", cx.config_path.display(), c.project.language)?;
            for w in &c.workloads {
                let obs = if workload_entry(&c.project.language, &w.run).is_some() { "replay" } else { "workload" };
                writeln!(t, "workload  {}: {}   [{}]", w.name, shell(&w.run), obs)?;
            }
            writeln!(
                t,
                "tests     {}",
                if c.checks.test.is_empty() { "(none: add [checks] test for stronger evidence)".into() } else { shell(&c.checks.test) }
            )?;
            writeln!(t, "native    {}", if c.native.enabled { "enabled" } else { "disabled" })?;
            if c.workloads.is_empty() {
                Response::new("inspect", "needs-input", "bfa.toml has no [[workload]]: add one so changes can be measured")
            } else {
                Response::new("inspect", "ready", format!("{} workload(s), {} session(s)", c.workloads.len(), sessions.len()))
            }
        }
        Err(e) => {
            writeln!(t, "config    {e:#}")?;
            let mut r = Response::new("inspect", "needs-input", "no usable bfa.toml");
            r.act("Create bfa.toml", "project", "bfa_init", json!({}));
            r
        }
    };
    if let Some(s) = sessions.last() {
        writeln!(t, "session   {s} (latest of {})", sessions.len())?;
        r.session = Some(s.clone());
    }
    if cfg.as_ref().is_ok_and(|c| !c.workloads.is_empty()) {
        r.act("Snapshot, run and profile the project", "runs", "bfa_scan", json!({}));
    }
    r.data = json!({"root": cx.root, "config": cx.config_path, "state": cx.store.dir, "sessions": sessions});
    Ok(r.with_text(t))
}

// ====================================================================== doctor
pub fn doctor(cx: &Ctx) -> Result<Response> {
    let mut t = String::new();
    let mut problems = 0;
    let mut line = |ok: bool, what: &str, detail: String| {
        if !ok {
            problems += 1;
        }
        let _ = writeln!(t, "{} {what:<12} {detail}", if ok { "ok  " } else { "FAIL" });
    };
    line(
        proc::capture("git", &["--version"]).is_some(),
        "git",
        proc::capture("git", &["--version"]).unwrap_or_else(|| "not found (required for snapshots)".into()),
    );
    let cfg = cx.cfg();
    let python = cfg.as_ref().map(|c| c.project.python.clone()).unwrap_or_else(|_| "python3".into());
    let pv = proc::capture(&python, &["--version"]);
    line(pv.is_some(), "python", pv.unwrap_or_else(|| format!("`{python}` not found (every built-in adapter runs on it)")));
    if let Some(l) = cfg.as_ref().ok().and_then(|c| crate::adapter::language(&c.project.language)).filter(|l| l.name != "python") {
        let (prog, args) = l.runtime.split_first().expect("a runtime command");
        let args: Vec<&str> = args.iter().map(String::as_str).collect();
        let v = proc::capture(prog, &args).map(|v| v.lines().next().unwrap_or_default().to_string());
        line(v.is_some(), l.name.as_str(), v.unwrap_or_else(|| format!("`{prog}` not found")));
    }
    let probe = cx.store.dir.join("probe");
    let target = cfg.as_ref().map(|c| c.native.target()).unwrap_or_default();
    match Toolchain::detect(&target, &probe) {
        Ok(tc) => line(true, "assembler", tc.describe().replace('\n', "; ")),
        Err(e) => line(false, "assembler", format!("{e:#} (needed for native ports only)")),
    }
    let home = crate::store::home();
    let writable = std::fs::create_dir_all(&home).is_ok();
    line(writable, "state", format!("{} {}", home.display(), if writable { "writable" } else { "NOT writable (set BFA_HOME)" }));
    match &cfg {
        Ok(c) => {
            line(true, "config", format!("{} parses", cx.config_path.display()));
            for w in &c.workloads {
                let prog = &w.run[0];
                let found = prog.contains('/') || proc::capture("sh", &["-c", &format!("command -v {prog}")]).is_some();
                line(found, "workload", format!("{}: `{}`{}", w.name, shell(&w.run), if found { "" } else { " — program not found" }));
            }
            let ai = match c.ai.provider.as_str() {
                "none" => "none (built-in recipes, the exact lowering and external agents still work)".to_string(),
                "anthropic" => {
                    let has = std::env::var("ANTHROPIC_API_KEY").is_ok()
                        || std::env::var("ANTHROPIC_AUTH_TOKEN").is_ok()
                        || proc::capture("ant", &["--version"]).is_some();
                    format!("anthropic{}", if has { "" } else { " — no credentials: run `ant auth login`, or set ANTHROPIC_API_KEY" })
                }
                p => p.to_string(),
            };
            line(true, "ai", ai);
        }
        Err(e) => line(false, "config", format!("{e:#}")),
    }
    let r = Response::new(
        "doctor",
        if problems == 0 { "ready" } else { "needs-input" },
        if problems == 0 { "environment ready".to_string() } else { format!("{problems} problem(s)") },
    );
    Ok(r.with_text(t))
}

// ====================================================================== languages
pub fn languages() -> Response {
    let mut t = String::new();
    for l in crate::adapter::languages() {
        let _ =
            writeln!(t, "{:<11}built-in adapter ({}, runs on {})", l.name, l.exts.iter().map(|x| format!(".{x}")).collect::<Vec<_>>().join(" "), l.runtime[0]);
        for a in &l.about {
            let _ = writeln!(t, "           {a}");
        }
    }
    t.push_str("other      any program speaking the BFA adapter protocol ([project] language = \"<command>\"), see docs/ADAPTER_PROTOCOL.md\n           compiled projects: `bfa tune` searches build flags with interleaved, controlled timing\n");
    let names: Vec<&str> = crate::adapter::languages().iter().map(|l| l.name.as_str()).collect();
    Response::new("languages", "ready", format!("{} built in; others via the adapter protocol", names.join(", "))).with_text(t)
}

// ====================================================================== init
/// The built-in language a project is written in: the first whose marker
/// file is present, else the one with the most source files at the top two
/// levels, else Python.
pub fn detect_language(root: &Path) -> &'static crate::adapter::Language {
    let langs = crate::adapter::languages();
    if let Some(l) = langs.iter().find(|l| l.markers.iter().any(|m| root.join(m).exists())) {
        return l;
    }
    let mut files = vec![];
    for dir in [root.to_path_buf(), root.join("src"), root.join("lib")] {
        if let Ok(d) = std::fs::read_dir(&dir) {
            files.extend(d.flatten().map(|e| e.file_name().to_string_lossy().to_string()));
        }
    }
    let count = |l: &crate::adapter::Language| files.iter().filter(|f| l.exts.iter().any(|x| f.ends_with(&format!(".{x}")))).count();
    langs.iter().filter(|l| count(l) > 0).max_by_key(|l| count(l)).unwrap_or(&langs[0])
}

pub fn init(cx: &Ctx, force: bool) -> Result<Response> {
    if cx.config_path.exists() && !force {
        let mut r = Response::new("init", "ready", format!("{} already exists", cx.config_path.display()));
        r.act("Check the setup", "read", "bfa_doctor", json!({}));
        return Ok(r);
    }
    let name = cx.root.file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_else(|| "project".into());
    let lang = detect_language(&cx.root);
    let workload = lang.workloads.iter().find(|f| cx.root.join(f).exists()).map(|f| lang.run.iter().map(|a| a.replace("{}", f)).collect::<Vec<_>>());
    let names: Vec<String> =
        std::fs::read_dir(&cx.root).map(|d| d.flatten().map(|e| e.file_name().to_string_lossy().to_string()).collect()).unwrap_or_default();
    let has_tests = names.iter().any(|n| {
        let source = lang.exts.iter().any(|x| n.ends_with(&format!(".{x}")));
        (source && (n.starts_with("test_") || n.contains("_test.") || n.contains("_spec."))) || ["tests", "test", "spec"].contains(&n.as_str())
    });
    let tests = (has_tests && !lang.tests.is_empty()).then(|| lang.tests.iter().map(|s| s.to_string()).collect());
    std::fs::write(&cx.config_path, template(&name, &lang.name, workload.clone(), tests))?;
    let mut r = Response::new("init", "ready", format!("wrote {} ({} project)", cx.config_path.display(), lang.display));
    if workload.is_none() {
        r.outcome = "needs-input".into();
        r.summary.push_str(": set [[workload]] run to a representative run of your program");
    }
    r.act("Check the setup", "read", "bfa_doctor", json!({}));
    r.act("Snapshot, run and profile", "runs", "bfa_scan", json!({}));
    Ok(r)
}

fn target_of(p: &Profiled) -> Target {
    Target {
        function: p.function.clone(),
        file: p.file.clone(),
        line: p.line,
        share: p.share,
        total_share: p.total_share,
        outside: p.outside,
        calls: p.calls,
        ..Default::default()
    }
}

/// Keep some of the targets' real calls from the workloads as replay cases.
fn capture(cx: &Ctx, cfg: &Config, s: &mut Session, targets: &mut [Target], rep: &mut Replayer) -> Result<()> {
    let names: Vec<String> = targets.iter().map(|t| t.function.clone()).collect();
    let can_capture = rep.adapter.has("capture");
    for w in cfg.workloads.iter().filter(|_| can_capture) {
        let Some(mut p) = probe_params(cfg, w) else {
            continue;
        };
        cx.say(&format!("capturing real calls from workload {}…", w.name));
        rep.adapter.use_env(&w.env)?;
        p["functions"] = json!(names);
        p["limit"] = json!(cfg.proof.replay_limit);
        p["general"] = json!(true);
        p["seed"] = json!(cfg.proof.seed);
        p["types"] = targets.iter().map(|t| (t.function.clone(), json!(t.types))).collect::<serde_json::Map<_, _>>().into();
        let mut r = match rep.call("capture", p, 3600) {
            Ok(r) => r,
            Err(e) => {
                s.notes.push(format!("capture failed for workload {}: {e:#}", w.name));
                continue;
            }
        };
        for t in targets.iter_mut() {
            // Moved, not cloned: a parsed sample of large arrays is big.
            let samples = match r.get_mut("samples").and_then(|m| m.get_mut(&t.function)).map(J::take) {
                Some(J::Array(cs)) => cs.into_iter().filter_map(|c| if let J::Array(a) = c { Some(a) } else { None }).collect(),
                _ => Vec::new(),
            };
            let mut cases = cx.store.load_cases(&s.id, &t.function).unwrap_or(Cases { function: t.function.clone(), ..Default::default() });
            let mut all: Vec<Vec<J>> = cases.visible.drain(..).chain(cases.held_out.drain(..)).collect();
            all.extend(samples);
            all.truncate(cfg.proof.replay_limit);
            let mut all = crate::lab::within_budget(all, |c| crate::lab::json_case_elems(c), crate::lab::REPLAY_ELEMS);
            let mut idx: Vec<usize> = (0..all.len()).collect();
            Rng::derive(cfg.proof.seed, &t.function).shuffle(&mut idx);
            let n_hold = ((all.len() as f64) * cfg.proof.held_out.0).round() as usize;
            for (k, i) in idx.iter().enumerate() {
                let case = std::mem::take(&mut all[*i]);
                if k < n_hold {
                    cases.held_out.push(case);
                } else {
                    cases.visible.push(case);
                }
            }
            t.captured = cases.visible.len();
            t.held_out = cases.held_out.len();
            // With what the workloads before this one passed.
            for (param, ty) in r["types"][&t.function].as_object().into_iter().flatten() {
                t.types.insert(param.clone(), ty.as_str().map(str::to_string));
            }
            t.distinct += r["distinct"][&t.function].as_u64().unwrap_or(0) as usize;
            t.unreplayable += r["skipped"][&t.function].as_u64().unwrap_or(0) as usize;
            cx.store.save_cases(&s.id, &cases)?;
        }
    }
    Ok(())
}

/// The session's copy of the project for measuring, built. It is made again when a later scan removed it.
pub fn lab(cx: &Ctx, cfg: &Config, session: &str) -> Result<PathBuf> {
    let dir = cx.store.lab(session);
    if !dir.exists() {
        cx.say("making the session's copy of the project again…");
        cx.store.checkout(session, &dir)?;
        cx.store.furnish(session, &dir, &cfg.project.needs)?;
        verify::build_kernels(cfg, &dir)?;
        if let Some(o) = verify::build_project(cfg, &dir)?.filter(|o| !o.ok()) {
            cx.store.remove_checkout(session, &dir)?;
            bail!("[checks] build {} on the unmodified snapshot:\n{}", o.describe(), o.tail(10));
        }
    }
    Ok(dir)
}

/// The search for kernels in that copy.
pub fn open_lab(cx: &Ctx, cfg: &Config, session: &str, targets: &[Target]) -> Result<Lab> {
    Lab::open(&lab(cx, cfg, session)?, cfg.typed(targets), &cx.store.session_dir(session).join("lab-state"), None)
}

/// Which of the targets can get a native kernel, and which have one.
fn eligibility(cx: &Ctx, cfg: &Config, session: &str, targets: &mut [Target]) -> Result<()> {
    if cfg.native.enabled && !targets.is_empty() {
        let mut lab = open_lab(cx, cfg, session, targets)?;
        lab.verbose = false;
        for t in targets {
            lab.eligibility(t);
        }
    }
    Ok(())
}

/// Functions named with `--focus` that the scan did not rank (a small share
/// of the time, a kernel that runs already, no profile) become targets too.
/// `focus` gets the adapter's id of each.
pub fn add_targets(cx: &Ctx, cfg: &Config, s: &mut Session, focus: &mut [String]) -> Result<()> {
    if focus.iter().all(|f| s.targets.iter().any(|t| &t.function == f)) {
        return Ok(());
    }
    let mut rep = Replayer::start(&cx.store, cfg, &lab(cx, cfg, &s.id)?, false)?;
    let mut targets: Vec<Target> = vec![];
    for f in focus.iter_mut() {
        let known = |id: &str, new: &[Target]| s.targets.iter().chain(new).any(|t| t.function == id);
        if known(f, &targets) {
            continue;
        }
        if let Some(p) = s.profile.iter().find(|p| &p.function == f) {
            targets.push(target_of(p));
            continue;
        }
        let (file, name) = file_and_function(f).map_or((None, f.as_str()), |(file, name)| (Some(file), name));
        let src = rep
            .call("function_source", json!({"function": name, "file": file}), 60)
            .with_context(|| format!("--focus {f} (a function id of `bfa context`, or file::function)"))?;
        *f = src["function"].as_str().unwrap_or(name).to_string();
        if !known(f, &targets) {
            targets.push(Target {
                function: f.clone(),
                file: src["file"].as_str().unwrap_or_default().to_string(),
                line: src["line"].as_u64().unwrap_or(0),
                unprofiled: true,
                ..Default::default()
            });
        }
    }
    let rows: Vec<J> = targets.iter().map(|t| json!({"function": t.function, "file": t.file, "line": t.line})).collect();
    for (function, (_, recipe)) in edit_targets(s, &mut rep, &rows) {
        if let Some(t) = targets.iter_mut().find(|t| t.function == function) {
            t.recipe = Some(recipe);
        }
    }
    capture(cx, cfg, s, &mut targets, &mut rep)?;
    drop(rep);
    eligibility(cx, cfg, &s.id, &mut targets)?;
    s.targets.extend(targets);
    cx.store.save_session(s)
}

/// Functions that a built-in same-language recipe applies to, with where
/// they are and what it would change: some of `rows`, or without any, of the
/// whole project.
fn edit_targets(s: &mut Session, rep: &mut Replayer, rows: &[J]) -> Vec<(String, (Target, String))> {
    if !rep.adapter.has("edits") {
        return vec![];
    }
    let r = match rep.call("edit_targets", json!({"functions": rows}), 300) {
        Ok(r) => r,
        Err(e) => {
            s.notes.push(format!("no built-in same-language edits: {e:#}"));
            return vec![];
        }
    };
    if let Some(n) = r["unread"].as_u64().filter(|n| *n > 0) {
        s.notes.push(format!("{n} source file(s) not searched for built-in same-language edits (it took too long); name functions with --focus"));
    }
    let text = |x: &J| x.as_str().unwrap_or_default().to_string();
    let found = r["functions"].as_array().cloned().unwrap_or_default();
    found
        .iter()
        .map(|f| {
            let t = Target { function: text(&f["function"]), file: text(&f["file"]), line: f["line"].as_u64().unwrap_or(0), ..Default::default() };
            (t.function.clone(), (t, recipe_texts(f).join("; ")))
        })
        .collect()
}

/// The recipes an adapter names, for people.
pub fn recipe_texts(found: &J) -> Vec<String> {
    let text = |x: &J| x.as_str().unwrap_or_default().to_string();
    found["recipes"].as_array().into_iter().flatten().map(|x| format!("{} ({})", text(&x["description"]), text(&x["recipe"]))).collect()
}

// ====================================================================== scan
/// How many functions that do little themselves are looked at besides the hottest, where their kernels would do all below them.
const OUTER: usize = 4;
/// How many sessions keep their copies of the project, the new one included.
const KEEP_COPIES: usize = 3;

#[derive(Default)]
pub struct ScanOpts {
    pub quick: bool,
    pub whole: bool,
    pub profile_command: Option<Vec<String>>,
    pub limit: usize,
}

/// The part of a workload's command that is not the program: what starts it, and builds it first (`dotnet run`). `own` is
/// how long the program ran while it was profiled. Below half a second, or half of the command, it does not matter.
fn outside_of_program(cfg: &Config, w: &crate::config::Workload, lab: &Path, b: &mut Baseline, own: Option<f64>) -> Result<f64> {
    let Some(own) = own.filter(|s| *s > 0.0) else { return Ok(0.0) };
    let most = |seconds: f64| seconds - own > 0.5 && own < seconds / 2.0;
    if most(b.seconds) {
        // The first run in a fresh copy may have built the program, and the next ones only start it.
        let out = verify::run_argv(cfg, &w.run, lab, &w.env, w.timeout.0)?;
        if out.ok() {
            b.seconds = b.seconds.min(out.elapsed.as_secs_f64());
        }
    }
    Ok(if most(b.seconds) {
        b.own_s = Some(own);
        1.0 - own / b.seconds
    } else {
        0.0
    })
}

pub fn scan(cx: &Ctx, o: &ScanOpts) -> Result<Response> {
    let cfg = cx.cfg()?;
    if cfg.workloads.is_empty() {
        bail!("bfa.toml has no [[workload]]");
    }
    let _lock = cx.store.lock()?;
    cx.say("snapshotting the project…");
    let (id, commit, files) = cx.store.snapshot(&cfg.project.exclude)?;
    let cfg_text = std::fs::read(&cx.config_path).unwrap_or_default();
    let mut s = Session {
        schema: SESSION_SCHEMA.into(),
        id: id.clone(),
        created: now(),
        root: cx.root.display().to_string(),
        base_commit: commit,
        files,
        config_sha: sha256_hex(&cfg_text),
        quick: o.quick,
        whole: o.whole,
        baselines: vec![],
        profile: vec![],
        targets: vec![],
        notes: vec![],
        attempts: vec![],
    };
    cx.store.tidy(KEEP_COPIES);
    let lab_dir = cx.store.lab(&id);
    cx.store.checkout(&id, &lab_dir)?;
    cx.store.furnish(&id, &lab_dir, &cfg.project.needs)?;
    // The project as it is runs the kernels it already has.
    if port::read_manifest(&lab_dir).is_some() {
        cx.say(&format!("building the kernels in {}/…", port::DIR));
        if let Some(o) = verify::build_kernels(&cfg, &lab_dir)?.filter(|o| !o.ok()) {
            s.notes.push(format!("the kernels in {}/ do not build ({}); measured without them: {}", port::DIR, o.describe(), o.tail(4)));
        }
    }
    if let Some(o) = verify::build_project(&cfg, &lab_dir)?.filter(|o| !o.ok()) {
        cx.store.save_session(&s)?;
        bail!("[checks] build {} on the unmodified snapshot:\n{}{}", o.describe(), o.tail(10), cx.store.left_out(&s.id));
    }
    // 1. clean runs
    for w in &cfg.workloads {
        cx.say(&format!("running workload {} in a clean checkout…", w.name));
        let out = verify::run_argv(&cfg, &w.run, &lab_dir, &w.env, w.timeout.0)?;
        if !out.ok() {
            cx.store.save_session(&s)?;
            bail!("workload {} {} on the unmodified snapshot:\n{}{}", w.name, out.describe(), out.tail(10), cx.store.left_out(&s.id));
        }
        let ignore: Vec<regex::Regex> = w.ignore_lines.iter().filter_map(|r| regex::Regex::new(r).ok()).collect();
        let observability = if o.profile_command.is_some() {
            "profile"
        } else if crate::adapter::language(&cfg.project.language).is_some() && workload_entry(&cfg.project.language, &w.run).is_some() {
            "replay"
        } else {
            "workload"
        };
        s.baselines.push(Baseline {
            workload: w.name.clone(),
            observability: observability.into(),
            seconds: out.elapsed.as_secs_f64(),
            own_s: None,
            peak_kb: out.peak_kb,
            stdout_sha: sha256_hex(&verify::filtered(&out.bytes, &ignore)),
            exit: "exit 0".into(),
        });
    }
    // 2. profile
    let mut rep = Replayer::start(&cx.store, &cfg, &lab_dir, true)?;
    for (w, baseline) in cfg.workloads.iter().zip(&mut s.baselines) {
        let mut outside = 0.0;
        let funcs: Vec<J> = if let Some(pc) = &o.profile_command {
            let req = json!({"version": 1, "workload": {"name": w.name, "run": w.run, "cwd": lab_dir}});
            let out = proc::run_measured(pc, &lab_dir, &BTreeMap::new(), Some(serde_json::to_vec(&req)?), Duration::from_secs(3600))?;
            if !out.ok() {
                bail!("profile command failed: {}", out.tail(5));
            }
            let v: J = serde_json::from_str(&out.stdout).context("profile command must print {\"functions\": [...]}")?;
            v["functions"].as_array().cloned().unwrap_or_default()
        } else if let Some(entry) = probe_params(&cfg, w).filter(|_| rep.adapter.has("profile")) {
            cx.say(&format!("profiling workload {}…", w.name));
            rep.adapter.use_env(&w.env)?;
            match rep.call("profile", entry, 3600) {
                Ok(r) => {
                    outside = outside_of_program(&cfg, w, &lab_dir, baseline, r["wall_s"].as_f64())?;
                    r["functions"].as_array().cloned().unwrap_or_default()
                }
                Err(e) => {
                    s.notes.push(format!("workload {}: profiling failed ({e:#}); name functions with --focus, or rank them with --profile-command", w.name));
                    vec![]
                }
            }
        } else {
            s.notes.push(if rep.adapter.has("profile") {
                format!(
                    "workload {}: not a {} entry point; timing and output checks only (use --profile-command to rank functions)",
                    w.name,
                    crate::adapter::display_name(&cfg.project.language)
                )
            } else {
                format!(
                    "workload {}: the {} adapter has no profiler; name functions with --focus, or rank them with --profile-command",
                    w.name,
                    crate::adapter::display_name(&cfg.project.language)
                )
            });
            vec![]
        };
        for f in funcs {
            let function = f["function"].as_str().unwrap_or_default().to_string();
            if function.is_empty() {
                continue;
            }
            s.profile.push(Profiled {
                function,
                file: f["file"].as_str().unwrap_or_default().to_string(),
                line: f["line"].as_u64().unwrap_or(0),
                self_s: f["self"].as_f64().unwrap_or(0.0),
                total_s: f["total"].as_f64().unwrap_or(0.0),
                calls: f["calls"].as_u64().unwrap_or(0),
                share: f["self_frac"].as_f64().or_else(|| f["share"].as_f64()).unwrap_or(0.0),
                total_share: f["cum_frac"].as_f64().or_else(|| f["share"].as_f64()).unwrap_or(0.0),
                outside,
                portable: f["portable"].as_bool().unwrap_or(true),
                why: f["why"].as_str().map(str::to_string),
                callers: serde_json::from_value(f["from"].clone()).unwrap_or_default(),
                workload: w.name.clone(),
            });
        }
    }
    // 3. targets: hot functions that can be ported, or that a built-in edit applies to
    let limit = if o.limit == 0 { 8 } else { o.limit };
    let mut ranked: Vec<Profiled> = s.profile.iter().filter(|p| o.whole || p.total_share >= cfg.project.min_share.0).cloned().collect();
    ranked.sort_by(|a, b| b.share.total_cmp(&a.share).then(b.total_share.total_cmp(&a.total_share)));
    let rows: Vec<J> = ranked.iter().map(|p| json!({"function": p.function, "file": p.file, "line": p.line})).collect();
    let edits: BTreeMap<String, (Target, String)> =
        if rows.is_empty() && !s.profile.is_empty() { BTreeMap::new() } else { edit_targets(&mut s, &mut rep, &rows).into_iter().collect() };
    let mut seen = std::collections::HashSet::new();
    let mut targets: Vec<Target> = vec![];
    for p in ranked.iter().filter(|p| p.portable || edits.contains_key(&p.function)) {
        if seen.insert(p.function.clone()) && targets.len() < limit {
            targets.push(Target { recipe: edits.get(&p.function).map(|e| e.1.clone()), ..target_of(p) });
        }
    }
    // Where kernels have what they call worked in, a function that does little itself may be the one to port.
    let mut outer: Vec<&Profiled> = ranked.iter().filter(|p| p.portable && s.profile.iter().any(|q| q.callers.contains_key(&p.function))).collect();
    outer.sort_by(|a, b| b.total_share.total_cmp(&a.total_share));
    let first = targets.len();
    for p in outer {
        if targets.len() < first + OUTER && !targets.iter().any(|t| t.function == p.function) {
            targets.push(target_of(p));
        }
    }
    let outer: Vec<String> = targets[first..].iter().map(|t| t.function.clone()).collect();
    if rows.is_empty() && !edits.is_empty() {
        s.notes.push(format!("a built-in same-language edit applies to {} function(s); no profile says which of them take time", edits.len()));
        targets.extend(edits.values().take(limit).map(|(t, recipe)| Target { recipe: Some(recipe.clone()), unprofiled: true, ..t.clone() }));
    }
    // 4. capture replay cases
    if !o.quick && !targets.is_empty() {
        if port::read_manifest(&lab_dir).is_some() {
            // Calls of the functions, not of the kernels that replace them.
            rep = Replayer::start(&cx.store, &cfg, &lab_dir, false)?;
        }
        capture(cx, &cfg, &mut s, &mut targets, &mut rep)?;
    }
    drop(rep);
    // 5. native eligibility
    eligibility(cx, &cfg, &id, &mut targets)?;
    for t in targets.iter_mut() {
        if let Some(p) = ranked.iter().find(|p| p.function == t.function && !p.portable) {
            (t.native, t.lowerable) = (false, false);
            t.native_reason = Some(no_port(p));
        }
    }
    targets.retain(|t| t.lowerable || !outer.contains(&t.function));
    choose(&mut targets, &s.profile);
    s.targets = targets;
    cx.store.save_session(&s)?;
    let share = |t: &Target| if t.unprofiled { "not profiled".to_string() } else { format!("{} self", pct(t.share)) };
    let top = s.targets.first().map(|t| format!("; top: {} ({})", t.function, share(t))).unwrap_or_default();
    let mut r = Response::new("scan", "measured", format!("session {id}: {} workload(s), {} target(s){top}", s.baselines.len(), s.targets.len()));
    r.session = Some(id.clone());
    r.data = json!({"session": id, "baselines": s.baselines, "targets": s.targets, "notes": s.notes});
    if let Some(t) = s.targets.first() {
        r.act("Rank strategies for the hot functions", "read", "bfa_plan", json!({}));
        r.act("See the hottest function in detail", "read", "bfa_context", json!({"focus": t.function}));
        r.act("Optimize automatically", "runs", "bfa_go", json!({"auto": true}));
    } else {
        r.data["hottest"] = json!(hottest(&s));
        r.act_by_hand(&s);
    }
    let text = context_text(&s, None, &cfg, &cx.store);
    Ok(r.with_text(text))
}

/// Why a function of the profile cannot be replaced by a port.
fn no_port(p: &Profiled) -> String {
    let why = p.why.as_deref().unwrap_or("it is a method, a generic or a local function, or in the program's entry file, a test or an ES module");
    format!("a port cannot replace it: {why}")
}

// ====================================================================== context
/// The functions that take the most time.
fn hottest(s: &Session) -> Vec<&Profiled> {
    let mut hot: Vec<&Profiled> = s.profile.iter().filter(|p| p.share >= 0.01).collect();
    hot.sort_by(|a, b| b.share.total_cmp(&a.share));
    let mut seen = std::collections::HashSet::new();
    hot.retain(|p| seen.insert(&p.function));
    hot.truncate(5);
    hot
}

fn context_text(s: &Session, focus: Option<&str>, cfg: &Config, store: &Store) -> String {
    let mut t = String::new();
    let _ = writeln!(t, "session {} — snapshot of {} ({} files)", s.id, s.root, s.files.len());
    for b in &s.baselines {
        let _ = writeln!(t, "  workload {:<10} {:.3}s, peak {} KiB, observability: {}", b.workload, b.seconds, b.peak_kb.unwrap_or(0), b.observability);
    }
    for n in s.baselines.iter().filter_map(Baseline::slow_start) {
        let _ = writeln!(t, "  note: {n}");
    }
    for n in &s.notes {
        let _ = writeln!(t, "  note: {n}");
    }
    if s.targets.is_empty() {
        let _ = writeln!(t, "  no hot function that can be ported or has a built-in edit (raise the workload size, or use --whole)");
        let hot = hottest(s);
        if !hot.is_empty() {
            let _ = writeln!(t, "\n  {:<38} {:>7} {:>7}  place", "where the time goes", "self", "total");
        } else if s.baselines.iter().any(|b| b.observability != "workload") {
            let _ = writeln!(t, "  the profile shows none of the project's functions at work");
        }
        for p in hot {
            let _ = writeln!(t, "  {:<38} {:>7} {:>7}  {}:{}", p.function, pct(p.share), pct(p.total_share), p.file, p.line);
            if !p.portable {
                let _ = writeln!(t, "      {}", no_port(p));
            }
        }
    } else if focus.is_none() {
        let _ = writeln!(t, "\n  {:<38} {:>7} {:>7} {:>8} {:>9}  options", "function", "self", "total", "est. max", "replay");
        for x in &s.targets {
            let port = if x.lowerable { "port (exact lowering)" } else { "port (needs a kernel)" };
            let options = match (x.recipe.is_some() && !x.ported, x.native) {
                _ if x.ported => "ported".to_string(),
                (false, _) if !x.within.is_empty() => format!("goes with the port of {}", x.within.join(", ")),
                (true, true) => format!("built-in edit, {port}"),
                (true, false) => "built-in edit".to_string(),
                (false, true) => port.to_string(),
                (false, false) => "same-language only".to_string(),
            };
            let [own, total, most] =
                if x.unprofiled { ["?", "?", "?"].map(String::from) } else { [pct(x.share), pct(x.total_share), format!("{:.2}x", est_max(x))] };
            let _ = writeln!(t, "  {:<38} {own:>7} {total:>7} {most:>8} {:>4}+{:<4}  {options}", x.function, x.captured, x.held_out);
        }
        for p in hottest(s).into_iter().filter(|p| p.share >= 0.05 && !s.targets.iter().any(|t| t.function == p.function)) {
            let of = s.targets.iter().find(|t| t.within.is_empty() && t.helpers.contains(&p.function));
            let why = of.map_or_else(|| no_port(p), |t| format!("goes with the port of {}", t.function));
            let _ = writeln!(t, "  {:<38} {:>7} {:>7}  {why}", p.function, pct(p.share), pct(p.total_share));
        }
    }
    if let Some(f) = focus {
        if let Some(x) = s.targets.iter().find(|x| x.function == f) {
            let _ = writeln!(t, "\n{} ({}:{})", x.function, x.file, x.line);
            let _ = writeln!(t, "  {}", time_share(x));
            let _ = writeln!(t, "  replay: {} captured + {} held out ({} distinct, {} not replayable)", x.captured, x.held_out, x.distinct, x.unreplayable);
            match (&x.signature, x.native) {
                (Some(sig), true) => {
                    let _ = writeln!(t, "  native: {sig}{}", if x.lowerable { " — exact lowering available" } else { "" });
                }
                _ => {
                    let _ = writeln!(t, "  native: not eligible ({})", x.native_reason.clone().unwrap_or_default().lines().next().unwrap_or(""));
                }
            }
            if let Some(r) = &x.recipe {
                let _ = writeln!(t, "  built-in edit: {r}");
            }
        }
        if let Some(c) = store.load_cases(&s.id, f) {
            let _ = writeln!(t, "  example calls:");
            for case in c.visible.iter().take(5) {
                let args: Vec<String> = decode_case(case).iter().map(|v| v.render(6)).collect();
                let _ = writeln!(t, "    {}({})", f.rsplit('.').next().unwrap_or(f), args.join(", "));
            }
        }
        let callers: Vec<String> = s.profile.iter().filter(|p| p.function == f).map(|p| p.workload.clone()).collect();
        if !callers.is_empty() {
            let _ = writeln!(t, "  seen in workload(s): {}", callers.join(", "));
        }
        for a in &s.attempts {
            if let Ok(at) = store.load_attempt(&s.id, a) {
                if at.focus.iter().any(|x| x == f) {
                    let _ = writeln!(t, "  attempt {} [{}]: {}", at.id, at.strategy.as_str(), at.state);
                }
            }
        }
        let _ = cfg;
    }
    t
}

pub fn context(cx: &Ctx, session: Option<&str>, focus: Option<&str>, attempt: Option<&str>, details: bool) -> Result<Response> {
    let cfg = cx.cfg()?;
    let s = cx.session(session)?;
    let focus = focus.map(|f| resolve_focus(&s, f)).transpose()?;
    let mut text = context_text(&s, focus.as_deref(), &cfg, &cx.store);
    let mut r = Response::new("context", "ready", format!("session {}", s.id));
    if let Some(a) = attempt {
        let at = cx.store.load_attempt(&s.id, a)?;
        let _ = writeln!(text, "\nattempt {} [{}] focus {}: {}", at.id, at.strategy.as_str(), at.focus.join(", "), at.state);
        if let Some(ev) = cx.store.latest_evidence(&s.id, &at) {
            text.push_str(&crate::report::evidence_text(&ev, details));
        }
        let _ = writeln!(text, "workspace: {}", cx.store.workspace(&s.id, &at.id).display());
        r.attempt = Some(at.id);
    }
    if let Some(f) = &focus {
        if details {
            let mut rep = Replayer::start(&cx.store, &cfg, &lab(cx, &cfg, &s.id)?, false)?;
            if let Ok(src) = rep.call("function_source", s.place(f), 60) {
                let _ = writeln!(text, "\n```{}\n{}```", crate::adapter::fence(&cfg.project.language), src["source"].as_str().unwrap_or(""));
            }
        }
        r.act("Plan this function", "read", "bfa_plan", json!({"focus": f}));
        r.act("Prepare a workspace for a hand edit", "write", "bfa_prepare", json!({"focus": f}));
    }
    r.session = Some(s.id.clone());
    r.data = json!({"session": s.id, "targets": s.targets, "focus": focus});
    Ok(r.with_text(text))
}

/// How much of the time a function takes, as far as the profile tells.
fn time_share(t: &Target) -> String {
    if t.unprofiled {
        return "no profile says how much time it takes".into();
    }
    let calls = if t.calls > 0 { format!(", {} calls", t.calls) } else { String::new() };
    format!("self {}, total {}{calls}; whole-program limit ≈{:.2}x (profiler estimate)", pct(t.share), pct(t.total_share), est_max(t))
}

// ====================================================================== plan
#[derive(Clone, Debug, Serialize)]
pub struct PlanItem {
    pub function: String,
    pub strategy: String,
    pub est_max: f64,
    pub share: f64,
    pub why: String,
    pub command: Vec<String>,
}

/// Whether the lab has something to try for a native kernel.
pub fn port_possible(cfg: &Config, t: &Target) -> bool {
    let candidates = || cfg.kernel(&t.function).is_some_and(|k| !k.candidates.is_empty());
    cfg.native.enabled && t.native && (t.lowerable || cfg.ai.provider != "none" || candidates())
}

pub fn plan_items(cfg: &Config, s: &Session, focus: &[String], mode: &str) -> Vec<PlanItem> {
    let has_ai = cfg.ai.provider != "none";
    let mut items = vec![];
    for t in s.targets.iter().filter(|t| focus.is_empty() || focus.contains(&t.function)) {
        let mut push = |strategy: &str, why: String, args: &[&str]| {
            items.push(PlanItem {
                function: t.function.clone(),
                strategy: strategy.into(),
                est_max: est_max(t),
                share: t.total_share,
                why,
                command: ["bfa"].iter().chain(args).chain(&["--focus", t.function.as_str()]).map(|a| a.to_string()).collect(),
            })
        };
        if mode != "port" && !t.ported {
            if let Some(r) = &t.recipe {
                push("same:recipe", format!("built-in edit: {r}"), &["go", "--same"]);
            }
        }
        if mode != "same" && port_possible(cfg, t) && (t.within.is_empty() || !focus.is_empty()) {
            if t.lowerable {
                push(
                    "port:lowering",
                    "exact lowering straight to assembly, then assembly-level search; the glue falls back for anything else".into(),
                    &["go", "--port"],
                );
            } else {
                push("port:search", "native kernel from the model-driven lab search".into(), &["go", "--port"]);
            }
        }
        if mode != "port" {
            if has_ai {
                push("same:editor", "same-language rewrite by the configured model".into(), &["go", "--same", "--no-recipes"]);
            } else {
                push("manual", "same-language edit by hand, or by an agent (`bfa go --same --agent CMD`)".into(), &["prepare"]);
            }
        }
    }
    items.sort_by(|a, b| b.share.total_cmp(&a.share));
    items
}

pub fn plan(cx: &Ctx, session: Option<&str>, focus: &[String], mode: &str) -> Result<Response> {
    let cfg = cx.cfg()?;
    let s = cx.session(session)?;
    let focus: Vec<String> = focus.iter().map(|f| resolve_focus(&s, f)).collect::<Result<_>>()?;
    let items = plan_items(&cfg, &s, &focus, mode);
    let mut t = String::new();
    for (i, it) in items.iter().enumerate() {
        let most = if it.share > 0.0 { format!("est. max {:.2}x", it.est_max) } else { "not profiled".into() };
        let _ = writeln!(t, "{:>2}. {:<36} {:<14} {most} — {}", i + 1, it.function, it.strategy, it.why);
    }
    if items.is_empty() {
        let _ = writeln!(t, "nothing to plan: no eligible targets (see `bfa context`)");
    }
    let mut r = Response::new("plan", "planned", format!("{} option(s)", items.len()));
    r.session = Some(s.id.clone());
    if let Some(first) = items.first() {
        let flag = if first.strategy.starts_with("port") { "port" } else { "same" };
        if first.strategy != "manual" {
            r.act(&format!("Run the top option ({})", first.strategy), "runs", "bfa_go", json!({"focus": [first.function], flag: true}));
        }
        r.act("Prepare a workspace to edit by hand", "write", "bfa_prepare", json!({"focus": first.function}));
    }
    r.data = json!({"session": s.id, "items": items});
    Ok(r.with_text(t))
}

// ====================================================================== prepare
pub fn new_attempt(cx: &Ctx, s: &mut Session, strategy: Strategy, focus: Vec<String>, port: bool) -> Result<Attempt> {
    let id = cx.store.next_attempt_id(s);
    let mut scope: Vec<String> = s.targets.iter().filter(|t| focus.contains(&t.function)).map(|t| t.file.clone()).collect();
    scope.sort();
    scope.dedup();
    let a = Attempt {
        id: id.clone(),
        created: now(),
        strategy,
        focus,
        scope,
        language: if port { "asm".into() } else { cx.cfg().map(|c| c.project.language).unwrap_or_else(|_| "python".into()) },
        state: "prepared".into(),
        patch_sha: None,
        notes: vec![],
        verifications: vec![],
        applied: None,
    };
    let workspace = cx.store.workspace(&s.id, &id);
    cx.store.checkout(&s.id, &workspace)?;
    if !port && matches!(a.strategy, Strategy::Manual | Strategy::SameAgent) {
        // Someone works in it.
        cx.store.furnish(&s.id, &workspace, &cx.cfg()?.project.needs)?;
    }
    cx.store.save_attempt(&s.id, &a)?;
    s.attempts.push(id);
    cx.store.save_session(s)?;
    Ok(a)
}

pub fn brief(cx: &Ctx, cfg: &Config, s: &Session, a: &Attempt, feedback: Option<&str>) -> Result<String> {
    let mut t = String::new();
    let ws = cx.store.workspace(&s.id, &a.id);
    let _ = writeln!(t, "# BFA attempt {} — {}\n", a.id, a.strategy.as_str());
    let _ = writeln!(t, "Make the focus function(s) faster without changing behaviour.\n");
    let _ = writeln!(t, "- Workspace: `{}` (a private checkout of a frozen snapshot)", ws.display());
    let _ = writeln!(t, "- Edit only: {}{}", a.scope.join(", "), if a.port() { " and bfa_native/kernels/*/kernel.s" } else { "" });
    let _ = writeln!(t, "- Focus: {}\n", a.focus.join(", "));
    let _ = writeln!(t, "## Rules\n");
    let _ = writeln!(
        t,
        "1. Identical behaviour for every input: return values, raised exception types, changes to mutable arguments, printed output, files written."
    );
    let _ = writeln!(t, "2. Change only the focus functions. New helpers must be private (`_name`). No module-level changes, no new dependencies.");
    let _ = writeln!(t, "3. Do not edit tests, workloads or bfa.toml; the verifier reconstructs your change in fresh checkouts.");
    if a.port() {
        let _ = writeln!(
            t,
            "4. Native kernels are assembly, written directly: `kernel.s` is the kernel (verified, built and shipped as-is) and the only kernel source; edit it directly. Its register-level ABI is in the comment at the top of each kernel.s (and `bfa contract FUNCTION`). `glue.s` is regenerated and must match, and `target.features` must list every ISA extension the instructions of kernel.s use (verify reads them and names any that are missing). Return BFA_FALLBACK (1) for any input you do not handle exactly, and preserve the callee-saved registers."
        );
    }
    let _ = writeln!(t, "\n## How it is judged\n");
    let _ = writeln!(
        t,
        "Fresh original, control and trial checkouts. Scope, build, tests{}, replay of captured calls (some held out from you) plus generated cases, {} planted bugs the replay must catch, workload output and files, then {}–{} interleaved timing rounds. Kept only if faster than max(noise, {}) with 95% confidence, no workload slower, memory growth ≤ {}.",
        if cfg.checks.test.is_empty() { " (none configured)" } else { "" },
        cfg.proof.planted_bugs,
        cfg.proof.runs,
        cfg.proof.max_runs,
        pct(cfg.proof.min_gain.0),
        pct(cfg.proof.max_memory_growth.0)
    );
    let mut rep = Replayer::start(&cx.store, cfg, &lab(cx, cfg, &s.id)?, false)?;
    for f in &a.focus {
        let _ = writeln!(t, "\n## {f}\n");
        if let Some(x) = s.targets.iter().find(|x| &x.function == f) {
            let _ = writeln!(t, "{}:{} — {}.", x.file, x.line, time_share(x));
        }
        if let Ok(src) = rep.call("function_source", s.place(f), 60) {
            let _ = writeln!(t, "\n```{}\n{}```", crate::adapter::fence(&cfg.project.language), src["source"].as_str().unwrap_or(""));
        }
        if let Some(c) = cx.store.load_cases(&s.id, f) {
            let _ = writeln!(t, "\nExample calls captured from the workload:\n");
            for case in c.visible.iter().take(6) {
                let args: Vec<String> = decode_case(case).iter().map(|v| v.render(8)).collect();
                let _ = writeln!(t, "- `{}({})`", f.rsplit('.').next().unwrap_or(f), args.join(", "));
            }
        }
    }
    if let Some(fb) = feedback {
        let _ = writeln!(t, "\n## Feedback from the last verification\n\n{fb}");
    }
    let _ = writeln!(t, "\nWhen done: `bfa verify --session {} --attempt {}`", s.id, a.id);
    Ok(t)
}

pub fn prepare(cx: &Ctx, session: Option<&str>, focus: &[String], port_mode: bool) -> Result<Response> {
    let cfg = cx.cfg()?;
    let _lock = cx.store.lock()?;
    let mut s = cx.session(session)?;
    if focus.is_empty() {
        bail!("prepare needs --focus FUNCTION");
    }
    let mut focus: Vec<String> = focus.iter().map(|f| resolve_focus(&s, f)).collect::<Result<_>>()?;
    add_targets(cx, &cfg, &mut s, &mut focus)?;
    let mut a = new_attempt(cx, &mut s, Strategy::Manual, focus.clone(), port_mode)?;
    let ws = cx.store.workspace(&s.id, &a.id);
    if port_mode {
        let mut lab = open_lab(cx, &cfg, &s.id, &s.targets)?;
        lab.verbose = false;
        let mut kernels = vec![];
        for f in &focus {
            let contract = lab.contract(f)?;
            let target = json!({"arch": lab.tc.arch, "os": lab.tc.os});
            let lowered = lab.call_raw("lower", json!({"contract": contract, "target": target}), 60).ok();
            let lowered = lowered.as_ref().filter(|l| l["language"].as_str().is_none_or(|x| x == "asm")).and_then(|l| l["source"].as_str().map(str::to_string));
            let origin = if lowered.is_some() { "lowering" } else { "stub" };
            let src = match lowered {
                Some(s) => s,
                None => crate::codegen::stub(&contract, &lab.tc.arch, &lab.tc.os)?,
            };
            let cand = crate::codegen::Candidate::new(&contract, &lab.tc, origin, None, src);
            kernels.push((contract, cand));
        }
        a.notes.extend(port::write(&ws, &mut lab, &kernels)?);
        a.notes.push("scaffolded bfa_native/ (the seed kernel is the exact lowering when available)".into());
    }
    let b = brief(cx, &cfg, &s, &a, None)?;
    std::fs::write(cx.store.attempt_dir(&s.id, &a.id).join("BRIEF.md"), &b)?;
    cx.store.save_attempt(&s.id, &a)?;
    let mut r = Response::new("prepare", "needs-edit", format!("attempt {} ready: edit {}", a.id, ws.display()));
    r.session = Some(s.id.clone());
    r.attempt = Some(a.id.clone());
    r.data = json!({"workspace": ws, "brief": cx.store.attempt_dir(&s.id, &a.id).join("BRIEF.md"), "scope": a.scope});
    r.act("Verify the edit", "runs", "bfa_verify", json!({"session": s.id, "attempt": a.id}));
    Ok(r.with_text(b))
}

// ====================================================================== verify
pub fn verify_attempt(cx: &Ctx, cfg: &Config, s: &mut Session, a: &mut Attempt, runs: Option<usize>) -> Result<Evidence> {
    let log = cx.log.clone();
    let opts = verify::Options { runs, log: Box::new(move |m: &str| log(m)) };
    verify::verify(&cx.store, cfg, s, a, &opts)
}

fn verdict_response(action: &str, s: &Session, a: &Attempt, ev: &Evidence) -> Response {
    let d = ev.conclusion.decision;
    let lvl = ev.conclusion.level.map(|l| format!(" at {l}")).unwrap_or_default();
    let mut r =
        Response::new(action, d.as_str(), format!("attempt {} {}{lvl}: {}", a.id, d.as_str(), ev.conclusion.reasons.first().cloned().unwrap_or_default()));
    r.session = Some(s.id.clone());
    r.attempt = Some(a.id.clone());
    r.data = json!({"evidence": ev});
    match d {
        Decision::Verified => {
            r.act("Review the change", "read", "bfa_diff", json!({"session": s.id, "attempt": a.id}));
            r.act("Install it into the project", "project", "bfa_apply", json!({"session": s.id, "attempt": a.id}));
        }
        Decision::Inconclusive => {
            r.act("Re-verify with more timing rounds", "runs", "bfa_verify", json!({"session": s.id, "attempt": a.id, "runs": 21}));
            r.act("See the evidence", "read", "bfa_context", json!({"session": s.id, "attempt": a.id, "details": true}));
        }
        Decision::Rejected => {
            r.act("See why", "read", "bfa_context", json!({"session": s.id, "attempt": a.id, "details": true}));
        }
    }
    r.act("Write a report", "read", "bfa_report", json!({"session": s.id, "attempt": a.id}));
    let text = crate::report::evidence_text(ev, false);
    r.with_text(text)
}

pub fn verify(cx: &Ctx, session: Option<&str>, attempt: Option<&str>, runs: Option<usize>) -> Result<Response> {
    let cfg = cx.cfg()?;
    let _lock = cx.store.lock()?;
    let mut s = cx.session(session)?;
    let mut a = cx.attempt(&s, attempt)?;
    if a.applied.is_some() {
        bail!("attempt {} is applied; `bfa undo` it before re-verifying", a.id);
    }
    let ev = verify_attempt(cx, &cfg, &mut s, &mut a, runs)?;
    Ok(verdict_response("verify", &s, &a, &ev))
}

// ====================================================================== status / history
pub fn status(cx: &Ctx, session: Option<&str>) -> Result<Response> {
    let s = cx.session(session)?;
    let mut t = String::new();
    let busy = cx.store.lock().is_err();
    let _ = writeln!(t, "session {}{}", s.id, if busy { " (another bfa command is running)" } else { "" });
    let mut list = vec![];
    for id in &s.attempts {
        let a = cx.store.load_attempt(&s.id, id)?;
        let ev = cx.store.latest_evidence(&s.id, &a);
        let gain = ev.as_ref().and_then(|e| e.timings.iter().map(|t| t.gain).reduce(f64::max)).map(|g| format!(" {g:.2}x")).unwrap_or_default();
        let lvl = ev.as_ref().and_then(|e| e.conclusion.level).map(|l| format!(" {l}")).unwrap_or_default();
        let _ = writeln!(t, "  {:<4} {:<14} {:<13}{gain}{lvl}  {}", a.id, a.strategy.as_str(), a.state, a.focus.join(", "));
        list.push(json!({"id": a.id, "strategy": a.strategy, "state": a.state, "focus": a.focus}));
    }
    if s.attempts.is_empty() {
        let _ = writeln!(t, "  no attempts yet");
    }
    let mut r = Response::new("status", if busy { "running" } else { "ready" }, format!("session {}: {} attempt(s)", s.id, s.attempts.len()));
    r.session = Some(s.id.clone());
    r.data = json!({"session": s.id, "attempts": list, "busy": busy});
    Ok(r.with_text(t))
}

pub fn history(cx: &Ctx) -> Result<Response> {
    let mut t = String::new();
    let mut out = vec![];
    for id in cx.store.sessions() {
        let Ok(s) = cx.store.load_session(&id) else { continue };
        let mut states = BTreeMap::<String, usize>::new();
        for a in &s.attempts {
            if let Ok(at) = cx.store.load_attempt(&id, a) {
                *states.entry(at.state).or_default() += 1;
            }
        }
        let st: Vec<String> = states.iter().map(|(k, v)| format!("{v} {k}")).collect();
        let _ = writeln!(
            t,
            "{id}  {} target(s), {} attempt(s){}",
            s.targets.len(),
            s.attempts.len(),
            if st.is_empty() { String::new() } else { format!(": {}", st.join(", ")) }
        );
        out.push(json!({"session": id, "targets": s.targets.len(), "attempts": s.attempts}));
    }
    let n = out.len();
    let mut r = Response::new("history", "ready", format!("{n} session(s)"));
    r.data = json!({"sessions": out});
    Ok(r.with_text(t))
}

// ====================================================================== diff
pub fn diff(cx: &Ctx, session: Option<&str>, attempt: Option<&str>) -> Result<Response> {
    let s = cx.session(session)?;
    let a = cx.attempt(&s, attempt)?;
    let saved = cx.store.saved_patch(&s.id, &a.id);
    let ws = cx.store.workspace(&s.id, &a.id);
    let draft = if ws.exists() { Some(cx.store.draft_patch(&s.id, &a.id)?.0) } else { None };
    let draft_changed = match (&saved, &draft) {
        (Some(x), Some(y)) => x != y,
        (None, Some(y)) => !y.is_empty(),
        _ => false,
    };
    let patch = if draft_changed { draft.clone().unwrap_or_default() } else { saved.clone().or(draft).unwrap_or_default() };
    let text = String::from_utf8_lossy(&patch).to_string();
    let mut r = Response::new(
        "diff",
        "ready",
        format!("attempt {} [{}]{}", a.id, a.state, if draft_changed { " — workspace has unverified changes (draftChanged)" } else { "" }),
    );
    r.session = Some(s.id.clone());
    r.attempt = Some(a.id.clone());
    r.data = json!({"draftChanged": draft_changed, "bytes": patch.len(), "state": a.state});
    if draft_changed {
        r.act("Verify the current workspace", "runs", "bfa_verify", json!({"session": s.id, "attempt": a.id}));
    } else if a.state == "verified" {
        r.act("Install it into the project", "project", "bfa_apply", json!({"session": s.id, "attempt": a.id}));
    }
    Ok(r.with_text(text))
}

// ====================================================================== report
pub fn report(cx: &Ctx, session: Option<&str>, attempt: Option<&str>) -> Result<Response> {
    let s = cx.session(session)?;
    let a = cx.attempt(&s, attempt)?;
    let ev = cx.store.latest_evidence(&s.id, &a).ok_or_else(|| anyhow!("attempt {} has not been verified", a.id))?;
    let patch = cx.store.saved_patch(&s.id, &a.id).unwrap_or_default();
    let md = crate::report::markdown(&s, &a, &ev, &patch);
    let dir = cx.store.attempt_dir(&s.id, &a.id);
    let mdp = dir.join(format!("report-{}.md", ev.id));
    let jp = dir.join(format!("report-{}.json", ev.id));
    let hp = dir.join(format!("report-{}.html", ev.id));
    std::fs::write(&mdp, &md)?;
    write_json(&jp, &json!({"session": s.id, "attempt": a, "evidence": ev}))?;
    std::fs::write(&hp, crate::report::html(&md))?;
    let mut r = Response::new("report", "ready", format!("wrote {}", mdp.display()));
    r.session = Some(s.id.clone());
    r.attempt = Some(a.id.clone());
    r.data = json!({"markdown": mdp, "json": jp, "html": hp});
    Ok(r.with_text(md))
}

// ====================================================================== apply / undo
pub fn apply(cx: &Ctx, session: Option<&str>, attempt: Option<&str>, build: bool, force: bool) -> Result<Response> {
    let cfg = cx.cfg()?;
    let _lock = cx.store.lock()?;
    let s = cx.session(session)?;
    let mut a = cx.attempt(&s, attempt)?;
    if a.applied.is_some() {
        bail!("attempt {} is already applied", a.id);
    }
    if a.state != "verified" && !force {
        bail!("attempt {} is {}, not verified (use --force to install unverified changes)", a.id, a.state);
    }
    let patch = cx.store.saved_patch(&s.id, &a.id).ok_or_else(|| anyhow!("attempt {} has no saved patch", a.id))?;
    if a.patch_sha.as_deref() != Some(&sha256_hex(&patch)) {
        bail!("the saved patch does not match the verified one");
    }
    let paths = cx.store.patch_paths(&s.id, &patch)?;
    // The project must still hold the snapshot's bytes for every path.
    let mut conflicts = vec![];
    for p in &paths {
        let cur = std::fs::read(cx.root.join(p)).ok().map(|b| sha256_hex(&b));
        if cur.as_ref() != s.files.get(p) {
            conflicts.push(p.clone());
        }
    }
    if !conflicts.is_empty() {
        bail!("these files changed since the snapshot, so the verified patch may not hold: {} (run `bfa scan` again)", conflicts.join(", "));
    }
    // Reconstruct the patched files in a scratch checkout, then install.
    let scratch = cx.store.attempt_dir(&s.id, &a.id).join("apply-scratch");
    cx.store.checkout(&s.id, &scratch)?;
    cx.store.apply_patch(&scratch, &patch)?;
    let backup = cx.store.attempt_dir(&s.id, &a.id).join("backup");
    let _ = std::fs::remove_dir_all(&backup);
    let mut installed = BTreeMap::new();
    let mut created = vec![];
    for p in &paths {
        let dst = cx.root.join(p);
        if dst.exists() {
            let b = backup.join(p);
            std::fs::create_dir_all(b.parent().unwrap())?;
            std::fs::copy(&dst, &b)?;
        } else {
            created.push(p.clone());
        }
        let src = scratch.join(p);
        if src.exists() {
            std::fs::create_dir_all(dst.parent().unwrap())?;
            std::fs::copy(&src, &dst)?;
            installed.insert(p.clone(), Some(sha256_hex(&std::fs::read(&dst)?)));
        } else {
            let _ = std::fs::remove_file(&dst);
            installed.insert(p.clone(), None);
        }
    }
    cx.store.remove_checkout(&s.id, &scratch)?;
    let mut built = false;
    let mut note = String::new();
    let mut data = json!({"files": paths});
    if paths.iter().any(|p| p.starts_with(&format!("{}/", port::DIR))) {
        let argv = crate::adapter::port_build(&cfg.project.language, &cfg.project.python);
        let command = argv.join(" ");
        let language = crate::adapter::display_name(&cfg.project.language);
        if argv.is_empty() {
            built = true;
            note = "; the project's own build assembles the kernels".into();
        } else if !build {
            note = format!("; the original {language} runs until `{command}` has built the kernels");
        } else {
            let o = proc::run_measured(&argv, &cx.root, &BTreeMap::new(), None, Duration::from_secs(900))?;
            built = o.ok();
            note = if built {
                format!("; the kernels are built here, and `{command}` builds them on any other machine")
            } else {
                format!("; native build FAILED ({}) — the original {language} runs until `{command}` succeeds", o.tail(3))
            };
        }
        data["build"] = json!(command);
    }
    a.applied = Some(Applied { at: now(), patch_sha: sha256_hex(&patch), installed, created, built });
    a.state = "applied".into();
    cx.store.save_attempt(&s.id, &a)?;
    let mut r = Response::new("apply", "applied", format!("installed attempt {} ({} file(s)){note}", a.id, paths.len()));
    r.session = Some(s.id.clone());
    r.attempt = Some(a.id.clone());
    r.data = data;
    r.act("Undo", "project", "bfa_undo", json!({"session": s.id, "attempt": a.id}));
    Ok(r.with_text(paths.join("\n")))
}

pub fn undo(cx: &Ctx, session: Option<&str>, attempt: Option<&str>, force: bool) -> Result<Response> {
    let _lock = cx.store.lock()?;
    let s = cx.session(session)?;
    let mut a = match attempt {
        Some(_) => cx.attempt(&s, attempt)?,
        None => {
            let id = s
                .attempts
                .iter()
                .rev()
                .find(|id| cx.store.load_attempt(&s.id, id).is_ok_and(|a| a.applied.is_some()))
                .ok_or_else(|| anyhow!("nothing applied in session {}", s.id))?;
            cx.store.load_attempt(&s.id, id)?
        }
    };
    let ap = a.applied.clone().ok_or_else(|| anyhow!("attempt {} is not applied", a.id))?;
    let mut changed = vec![];
    for (p, h) in &ap.installed {
        let cur = std::fs::read(cx.root.join(p)).ok().map(|b| sha256_hex(&b));
        if &cur != h {
            changed.push(p.clone());
        }
    }
    if !changed.is_empty() && !force {
        bail!("these files changed after apply; undo would overwrite your edits: {} (use --force)", changed.join(", "));
    }
    let backup = cx.store.attempt_dir(&s.id, &a.id).join("backup");
    for p in ap.installed.keys() {
        let dst = cx.root.join(p);
        if ap.created.contains(p) {
            let _ = std::fs::remove_file(&dst);
            // remove now-empty directories we created
            let mut d = dst.parent().map(Path::to_path_buf);
            while let Some(dir) = d {
                if dir == cx.root || std::fs::remove_dir(&dir).is_err() {
                    break;
                }
                d = dir.parent().map(Path::to_path_buf);
            }
        } else {
            std::fs::copy(backup.join(p), &dst).with_context(|| format!("restoring {p}"))?;
        }
    }
    // build products of a port this attempt created (any language's runtime)
    if ap.created.iter().any(|p| p == &format!("{}/kernels.json", port::DIR)) {
        for d in ["_build", "__pycache__"] {
            let _ = std::fs::remove_dir_all(cx.root.join(port::DIR).join(d));
        }
        let _ = std::fs::remove_dir(cx.root.join(port::DIR));
    }
    a.applied = None;
    a.state = "undone".into();
    cx.store.save_attempt(&s.id, &a)?;
    let mut r = Response::new("undo", "undone", format!("restored {} file(s) from attempt {}", ap.installed.len(), a.id));
    r.session = Some(s.id.clone());
    r.attempt = Some(a.id.clone());
    Ok(r)
}

// ====================================================================== contract
pub fn contract(cx: &Ctx, session: Option<&str>, function: &str) -> Result<Response> {
    let cfg = cx.cfg()?;
    let s = cx.session(session)?;
    let f = resolve_focus(&s, function)?;
    let mut lab = open_lab(cx, &cfg, &s.id, &s.targets)?;
    lab.verbose = false;
    let c = lab.contract(&f)?;
    let mut t = format!("{}\n\n", c.summary());
    for fact in &c.facts {
        let _ = writeln!(t, "- [{:?}] {}: {}", fact.provenance, fact.id, fact.text);
    }
    let _ = writeln!(t, "\n{}", c.abi(std::env::consts::ARCH, std::env::consts::OS));
    let mut r = Response::new("contract", "ready", c.summary());
    r.session = Some(s.id.clone());
    r.data = json!({"contract": c});
    Ok(r.with_text(t))
}

// ====================================================================== tune
pub fn tune(cx: &Ctx) -> Result<Response> {
    let cfg = cx.cfg()?;
    let t = cfg.tune.clone().ok_or_else(|| anyhow!("add a [tune] section to bfa.toml"))?;
    let _lock = cx.store.lock()?;
    // Work in a private copy, never in the project.
    let files = crate::store::project_files(&cx.root, &cfg.project.exclude)?;
    let work = cx.store.dir.join("tune").join(format!("{}", now()));
    for f in &files {
        let dst = work.join("src").join(f);
        std::fs::create_dir_all(dst.parent().unwrap())?;
        std::fs::copy(cx.root.join(f), &dst)?;
    }
    let tc = Toolchain::detect(&cfg.native.target(), &cx.store.dir.join("probe"))?;
    let bar = crate::tune::Bar { metric: cfg.native.bench.metric, min_gain: cfg.proof.min_gain.0, confidence: cfg.proof.confidence };
    let log = cx.log.clone();
    let rep = crate::tune::tune(&work.join("src"), &work, &t, &bar, &tc.arch, cfg.proof.seed, &move |m| log(&m))?;
    let md = crate::tune::markdown(&rep);
    let _ = std::fs::remove_dir_all(work.join("src"));
    let best = rep.best.map(|b| rep.variants[b].name.clone());
    let mut r = Response::new(
        "tune",
        if best.is_some() { "verified" } else { "rejected" },
        match &best {
            Some(b) => format!("best variant: {b}"),
            None => "no variant beat the baseline with confidence".into(),
        },
    );
    r.data = json!({"report": rep});
    Ok(r.with_text(md))
}
