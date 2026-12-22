//! `bfa go`: the automatic loop.
//!
//! * **port**: for each eligible hot function the native lab searches for a
//!   verified assembly kernel (the exact lowering straight to assembly,
//!   hand-written assembly, the model, assembly-level edits). Winners are packaged into one bundled attempt (or one
//!   per function with `--separate`) and verified at patch level. A bundle
//!   that does not verify is retried one kernel at a time.
//! * **same**: built-in recipes first, then the configured model, then an
//!   external agent (`--agent PROGRAM`, brief on stdin, edits the workspace),
//!   each with up to `--rounds` verification feedback rounds.
//! * **auto**: port where a function is eligible, same-language otherwise or
//!   when the port does not verify.

use crate::ai;
use crate::codegen::Candidate;
use crate::config::Config;
use crate::lab::Lab;
use crate::model::{Attempt, Evidence, Session, Strategy};
use crate::ops::{add_targets, brief, new_attempt, resolve_focus, verify_attempt, Ctx, Response};
use crate::port;
use crate::proc;
use crate::verify::{decode_cases, Replayer};
use anyhow::{bail, Result};
use bfa_core::{Contract, Decision};
use serde_json::json;
use std::collections::BTreeMap;
use std::fmt::Write as _;
use std::time::Duration;

#[derive(Clone, Debug, Default)]
pub struct GoOpts {
    /// `port`, `same` or `auto`.
    pub mode: String,
    pub focus: Vec<String>,
    pub also: Vec<String>,
    pub separate: bool,
    /// Skip the built-in same-language recipes (go straight to the model or agent).
    pub no_recipes: bool,
    pub limit: usize,
    pub agent: Option<Vec<String>>,
    pub rounds: usize,
    pub runs: Option<usize>,
}

/// The argv for `--agent`. `claude` and `codex` are presets that run those
/// CLIs non-interactively with file tools limited to the workspace (the
/// agent's working directory); anything else is split like a shell command.
pub fn agent_command(spec: &str) -> Vec<String> {
    let v: Vec<&str> = match spec.trim() {
        "claude" => vec!["claude", "-p", "--allowedTools", "Read,Edit,Write,Glob,Grep"],
        "codex" => vec!["codex", "exec", "--sandbox", "workspace-write", "-"],
        other => return crate::adapter::shell_words(other),
    };
    v.into_iter().map(str::to_string).collect()
}

fn edit_system(language: &str) -> String {
    let (lang, fence) = (crate::adapter::display_name(language), crate::adapter::fence(language));
    format!(
        "You are a performance engineer making one {lang} function faster without changing its behaviour. \
Behaviour includes return values, the type of any exception raised, changes made to mutable arguments, and output. \
The function will be verified by replaying real calls (some hidden from you), generated variants of them, the project's tests, \
and whole-program output comparison; it is kept only if the whole program is measurably faster. \
Reply with exactly one ```{fence} block containing the complete new definition of the function (same name and signature). \
You may add private helper functions (names starting with `_`) inside the same block, before the function. \
Do not import new third-party modules or packages."
    )
}

fn extract_code(text: &str, fence: &str) -> Option<String> {
    let tagged = format!("```{fence}");
    let short = if fence == "python" { "```py" } else { "```" };
    for tag in [tagged.as_str(), short, "```"] {
        if let Some(i) = text.find(tag) {
            let rest = &text[i + tag.len()..];
            let rest = rest.strip_prefix('\n').unwrap_or(rest);
            if let Some(j) = rest.find("```") {
                return Some(rest[..j].to_string());
            }
        }
    }
    None
}

struct Run<'a> {
    cx: &'a Ctx,
    cfg: Config,
    s: Session,
    results: Vec<(Attempt, Evidence)>,
    /// Functions ported before, with the very kernel the lab found again.
    kept: Vec<String>,
    notes: Vec<String>,
    separate: bool,
    runs: Option<usize>,
}

impl Run<'_> {
    fn say(&self, m: &str) {
        (self.cx.log)(m)
    }

    fn verify(&mut self, mut a: Attempt) -> Result<Decision> {
        let ev = verify_attempt(self.cx, &self.cfg, &mut self.s, &mut a, self.runs)?;
        let d = ev.conclusion.decision;
        self.say(&format!("  {} [{}] {}: {}", a.id, a.strategy.as_str(), d.as_str(), ev.conclusion.reasons.first().cloned().unwrap_or_default()));
        self.results.push((a, ev));
        Ok(d)
    }

    // ---------------------------------------------------------------- port
    fn port(&mut self, targets: &[String]) -> Result<Vec<String>> {
        let sid = self.s.id.clone();
        let lab_dir = self.cx.store.session_dir(&sid).join("lab");
        let mut lab = Lab::open(&lab_dir, self.cfg.clone(), &self.cx.store.session_dir(&sid).join("lab-state"), None)?;
        lab.logger = Some(self.cx.log.clone());
        let mut winners: Vec<(Contract, Candidate, bool)> = vec![];
        for f in targets {
            let share = self.s.targets.iter().find(|t| &t.function == f).map(|t| t.total_share);
            let captured = self.cx.store.load_cases(&sid, f).map(|c| decode_cases(&c.visible)).unwrap_or_default();
            self.say(&format!("lab: searching for a native kernel for {f}"));
            let rep = lab.search(f, share, captured);
            match (rep.winner, rep.contract) {
                (Some(w), Some(c)) => {
                    let ev = &rep.evaluations[w];
                    self.say(&format!("  lab winner {} at {}", ev.candidate.label(), ev.level.map(|l| l.to_string()).unwrap_or_default()));
                    let exact = ev.candidate.origin.starts_with("lowering");
                    winners.push((c, ev.candidate.clone(), exact));
                }
                _ => self.notes.push(format!("{f}: no native kernel ({})", rep.reason.unwrap_or_else(|| "no verified candidate".into()))),
            }
        }
        if winners.is_empty() {
            return Ok(vec![]);
        }
        let mut verified = vec![];
        let package = |run: &mut Run, lab: &mut Lab, group: &[(Contract, Candidate, bool)]| -> Result<Decision> {
            let strategy = if group.iter().all(|g| g.2) { Strategy::PortLowering } else { Strategy::PortSearch };
            let focus: Vec<String> = group.iter().map(|g| g.0.function.clone()).collect();
            let a = new_attempt(run.cx, &mut run.s, strategy, focus, true)?;
            let ws = run.cx.store.workspace(&run.s.id, &a.id);
            let kernels: Vec<(Contract, Candidate)> = group.iter().map(|g| (g.0.clone(), g.1.clone())).collect();
            let notes = port::write(&ws, lab, &kernels)?;
            run.notes.extend(notes);
            if run.cx.store.draft_patch(&run.s.id, &a.id)?.0.is_empty() {
                run.cx.store.drop_attempt(&mut run.s, &a.id)?;
                run.kept.extend(a.focus);
                return Ok(Decision::Verified);
            }
            let b = brief(run.cx, &run.cfg, &run.s, &a, None)?;
            std::fs::write(run.cx.store.attempt_dir(&run.s.id, &a.id).join("BRIEF.md"), b)?;
            run.verify(a)
        };
        let bundle = !self.separate && winners.len() > 1;
        if bundle {
            self.say(&format!("bundling {} kernels into one attempt", winners.len()));
            if package(self, &mut lab, &winners)? == Decision::Verified {
                return Ok(winners.iter().map(|w| w.0.function.clone()).collect());
            }
            self.say("the bundle did not verify; trying each kernel on its own");
        }
        for w in &winners {
            if package(self, &mut lab, std::slice::from_ref(w))? == Decision::Verified {
                verified.push(w.0.function.clone());
            }
        }
        Ok(verified)
    }

    // ---------------------------------------------------------------- same
    fn same(&mut self, f: &str, opts: &GoOpts) -> Result<bool> {
        let sid = self.s.id.clone();
        let lab_dir = self.cx.store.session_dir(&sid).join("lab");
        let mut rep = Replayer::start(&self.cx.store, &self.cfg, &lab_dir, false)?;
        let src = rep.call("function_source", json!({"function": f}), 60)?;
        let file = src["file"].as_str().unwrap_or_default().to_string();
        let qual = f.strip_prefix(&format!("{}.", file.trim_end_matches(".py").trim_end_matches("/__init__").replace('/', "."))).unwrap_or(f).to_string();
        let mut focus = vec![f.to_string()];
        focus.extend(opts.also.iter().cloned());
        let replace = |run: &Run, rep: &mut Replayer, a: &Attempt, new_src: &str| -> Result<()> {
            let ws = run.cx.store.workspace(&run.s.id, &a.id);
            let text = std::fs::read_to_string(ws.join(&file))?;
            let r = rep.call("replace_function", json!({"text": text, "qualname": qual, "source": new_src}), 60)?;
            std::fs::write(ws.join(&file), r["text"].as_str().unwrap_or(&text))?;
            Ok(())
        };
        // 1. built-in recipes
        let recipes = if opts.no_recipes { json!({}) } else { rep.call("recipes", json!({"function": f}), 60)? };
        for rc in recipes["recipes"].as_array().cloned().unwrap_or_default() {
            self.say(&format!("same-language recipe {} for {f}", rc["recipe"].as_str().unwrap_or("?")));
            let mut a = new_attempt(self.cx, &mut self.s, Strategy::SameRecipe, focus.clone(), false)?;
            a.notes.push(format!("recipe {}: {}", rc["recipe"].as_str().unwrap_or("?"), rc["description"].as_str().unwrap_or("")));
            replace(self, &mut rep, &a, rc["source"].as_str().unwrap_or_default())?;
            self.cx.store.save_attempt(&sid, &a)?;
            if self.verify(a)? == Decision::Verified {
                return Ok(true);
            }
        }
        let rounds = opts.rounds.clamp(1, 4);
        // 2. the configured model
        if self.cfg.ai.provider != "none" {
            if let Some(provider) = ai::provider(&self.cfg.ai, &self.cx.store.session_dir(&sid).join("ai"))? {
                let a = new_attempt(self.cx, &mut self.s, Strategy::SameEditor, focus.clone(), false)?;
                let mut feedback: Option<String> = None;
                for round in 0..rounds.min(self.cfg.ai.calls_per_function.max(1)) {
                    let prompt = brief(self.cx, &self.cfg, &self.s, &a, feedback.as_deref())?;
                    self.say(&format!("asking {} for a same-language edit of {f} (round {})", provider.name(), round + 1));
                    let answer = match provider.complete(&edit_system(&self.cfg.project.language), &prompt) {
                        Ok(t) => t,
                        Err(e) => {
                            self.notes.push(format!("{f}: model error: {e:#}"));
                            break;
                        }
                    };
                    let fence = crate::adapter::fence(&self.cfg.project.language);
                    let Some(code) = extract_code(&answer, fence) else {
                        feedback = Some(format!("Your reply had no ```{fence} block."));
                        continue;
                    };
                    if let Err(e) = replace(self, &mut rep, &a, &code) {
                        feedback = Some(format!("Your code could not be put in place: {e:#}"));
                        continue;
                    }
                    let mut at = self.cx.store.load_attempt(&sid, &a.id)?;
                    at.state = "draft".into();
                    let d = self.verify(at)?;
                    if d == Decision::Verified {
                        return Ok(true);
                    }
                    feedback = self.results.last().map(|(_, ev)| ev.conclusion.reasons.join("\n"));
                }
            }
        }
        // 3. an external agent
        if let Some(agent) = &opts.agent {
            let a = new_attempt(self.cx, &mut self.s, Strategy::SameAgent, focus.clone(), false)?;
            let ws = self.cx.store.workspace(&sid, &a.id);
            let mut feedback: Option<String> = None;
            for round in 0..rounds {
                let b = brief(self.cx, &self.cfg, &self.s, &a, feedback.as_deref())?;
                let bp = self.cx.store.attempt_dir(&sid, &a.id).join("BRIEF.md");
                std::fs::write(&bp, &b)?;
                self.say(&format!("running agent `{}` on {f} (round {})", agent.join(" "), round + 1));
                let mut env = BTreeMap::new();
                env.insert("BFA_WORKSPACE".to_string(), ws.display().to_string());
                env.insert("BFA_BRIEF".to_string(), bp.display().to_string());
                env.insert("BFA_ATTEMPT".to_string(), a.id.clone());
                env.insert("BFA_SESSION".to_string(), sid.clone());
                env.insert("BFA_FOCUS".to_string(), focus.join(","));
                let out = proc::run_measured(agent, &ws, &env, Some(b.into_bytes()), Duration::from_secs(self.cfg.ai.timeout_secs))?;
                if !out.ok() {
                    self.notes.push(format!("{f}: agent {}: {}", out.describe(), out.tail(3)));
                    break;
                }
                let at = self.cx.store.load_attempt(&sid, &a.id)?;
                let (patch, _) = self.cx.store.draft_patch(&sid, &a.id)?;
                if patch.is_empty() {
                    self.notes.push(format!("{f}: the agent made no changes"));
                    break;
                }
                if self.verify(at)? == Decision::Verified {
                    return Ok(true);
                }
                feedback = self.results.last().map(|(_, ev)| ev.conclusion.reasons.join("\n"));
            }
        }
        Ok(false)
    }
}

pub fn go(cx: &Ctx, session: Option<&str>, opts: &GoOpts) -> Result<Response> {
    let cfg = cx.cfg()?;
    let _lock = cx.store.lock()?;
    let sid = cx.store.resolve_session(session)?;
    let mut s = cx.store.load_session(&sid)?;
    let mode = if opts.mode.is_empty() { "auto" } else { opts.mode.as_str() };
    let limit = if opts.limit == 0 { 3 } else { opts.limit };
    let focus: Vec<String> = if opts.focus.is_empty() {
        s.targets.iter().filter(|t| !t.ported).take(limit).map(|t| t.function.clone()).collect()
    } else {
        opts.focus.iter().map(|f| resolve_focus(&s, f)).collect::<Result<_>>()?
    };
    if focus.is_empty() {
        if s.targets.is_empty() {
            bail!("no targets: the scan found no portable hot functions (see `bfa context`, or pass --focus)");
        }
        bail!("every hot function the scan found is ported already (see `bfa context`, or pass --focus)");
    }
    add_targets(cx, &cfg, &mut s, &focus)?;
    let mut run = Run { cx, cfg: cfg.clone(), s, results: vec![], kept: vec![], notes: vec![], separate: opts.separate, runs: opts.runs };
    let mut done: Vec<String> = vec![];
    if mode == "port" || mode == "auto" {
        let eligible: Vec<String> =
            focus.iter().filter(|f| cfg.native.enabled && run.s.targets.iter().any(|t| &t.function == *f && t.native)).cloned().collect();
        for f in focus.iter().filter(|f| !eligible.contains(f)) {
            if mode == "port" {
                let why = run
                    .s
                    .targets
                    .iter()
                    .find(|t| &t.function == f)
                    .and_then(|t| t.native_reason.clone())
                    .unwrap_or_else(|| "[native] enabled is off in bfa.toml".into());
                run.notes.push(format!("{f}: not eligible for a native port ({})", why.lines().next().unwrap_or("")));
            }
        }
        if !eligible.is_empty() {
            done.extend(run.port(&eligible)?);
        }
    }
    if mode == "same" || mode == "auto" {
        let todo: Vec<String> = focus.iter().filter(|f| !done.contains(f)).cloned().collect();
        for f in &todo {
            if run.same(f, opts)? {
                done.push(f.clone());
            }
        }
    }
    // ------------------------------------------------------------ response
    let best = run.results.iter().filter(|(_, e)| e.conclusion.decision == Decision::Verified).max_by(|a, b| {
        let g = |e: &Evidence| e.timings.iter().map(|t| t.gain_low).fold(0.0, f64::max);
        g(&a.1).total_cmp(&g(&b.1))
    });
    let mut t = String::new();
    for (a, e) in &run.results {
        let gain = e.timings.iter().map(|t| format!("{} {:.2}x", t.workload, t.gain)).collect::<Vec<_>>().join(", ");
        let lvl = e.conclusion.level.map(|l| format!(" {l}")).unwrap_or_default();
        let _ = writeln!(t, "{:<4} {:<14} {:<13}{lvl} {gain}  {}", a.id, a.strategy.as_str(), e.conclusion.decision.as_str(), a.focus.join(", "));
        for r in e.conclusion.reasons.iter().take(2) {
            let _ = writeln!(t, "       {r}");
        }
    }
    for n in &run.notes {
        let _ = writeln!(t, "note: {n}");
    }
    let outcome = if best.is_some() {
        "verified"
    } else if run.results.iter().any(|(_, e)| e.conclusion.decision == Decision::Inconclusive) {
        "inconclusive"
    } else if !run.results.is_empty() {
        "rejected"
    } else if !run.kept.is_empty() {
        "ready"
    } else {
        "needs-input"
    };
    let summary = match best {
        Some((a, e)) => format!(
            "attempt {} verified{}: {}",
            a.id,
            e.conclusion.level.map(|l| format!(" at {l}")).unwrap_or_default(),
            e.timings.iter().map(|t| format!("{} {:.2}x", t.workload, t.gain)).collect::<Vec<_>>().join(", ")
        ),
        None if run.results.is_empty() && !run.kept.is_empty() => format!("{}: ported already, with this very kernel", run.kept.join(", ")),
        None if run.results.is_empty() => format!("no attempt could be made{}", run.notes.first().map(|n| format!(": {n}")).unwrap_or_default()),
        None => format!("{} attempt(s), none verified", run.results.len()),
    };
    let mut r = Response::new("go", outcome, summary);
    r.session = Some(run.s.id.clone());
    if let Some((a, _)) = best {
        r.attempt = Some(a.id.clone());
        r.act("Review the change", "read", "bfa_diff", json!({"session": run.s.id, "attempt": a.id}));
        r.act("Install it into the project", "project", "bfa_apply", json!({"session": run.s.id, "attempt": a.id}));
    } else if let Some(f) = focus.first() {
        r.act("Prepare a workspace to edit by hand", "write", "bfa_prepare", json!({"session": run.s.id, "focus": f}));
    }
    r.data = json!({
        "attempts": run.results.iter().map(|(a, e)| json!({"id": a.id, "strategy": a.strategy, "focus": a.focus, "decision": e.conclusion.decision, "level": e.conclusion.level, "timings": e.timings})).collect::<Vec<_>>(),
        "notes": run.notes,
    });
    Ok(r.with_text(t))
}

#[cfg(test)]
mod tests {
    #[test]
    fn agent_presets() {
        assert_eq!(super::agent_command("claude")[..2], ["claude", "-p"]);
        assert_eq!(super::agent_command("codex").last().unwrap(), "-");
        assert_eq!(super::agent_command("python3 agent.py --x 'a b'"), ["python3", "agent.py", "--x", "a b"]);
    }

    #[test]
    fn extracts_code_blocks() {
        assert_eq!(super::extract_code("x\n```python\ndef f():\n    return 1\n```\n", "python").unwrap(), "def f():\n    return 1\n");
        assert_eq!(super::extract_code("```ruby\ndef f = 1\n```", "ruby").unwrap(), "def f = 1\n");
        assert!(super::extract_code("no code", "python").is_none());
        assert!(super::edit_system("ruby").contains("one Ruby function") || super::edit_system("ruby").contains("one source function"));
    }
}
