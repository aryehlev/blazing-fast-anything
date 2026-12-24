//! `bfa go`: the automatic loop.
//!
//! * **port**: for each eligible hot function the native lab searches for a
//!   verified assembly kernel (the exact lowering straight to assembly,
//!   hand-written assembly, the model, assembly-level edits). Winners are packaged into one bundled attempt (or one
//!   per function with `--separate`) and verified at patch level. A bundle
//!   that does not verify is retried one kernel at a time.
//! * **same**: built-in recipes first, bundled in the same way, then the
//!   configured model, then an external agent (`--agent PROGRAM`, brief on
//!   stdin, edits the workspace), each with up to `--rounds` verification
//!   feedback rounds.
//! * **auto**: recipes, then ports of what is eligible (but for functions
//!   that a recipe brought near the limit of their share), then the model or
//!   the agent for functions that neither helped.

use crate::ai;
use crate::codegen::Candidate;
use crate::config::Config;
use crate::lab::Lab;
use crate::model::{Attempt, Baseline, Evidence, Session, Strategy, Target};
use crate::ops::{add_targets, brief, est_max, lab, new_attempt, open_lab, port_possible, resolve_focus, verify_attempt, Ctx, Response};
use crate::port;
use crate::proc;
use crate::verify::{decode_cases, Replayer};
use anyhow::{anyhow, Result};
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
        let mut lab = open_lab(self.cx, &self.cfg, &sid, &self.s.targets)?;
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

    // ---------------------------------------------------------------- built-in edits
    /// The same-language recipes, in one attempt with every function they
    /// apply to; if that does not verify, in one for each function.
    fn recipes(&mut self, targets: &[String]) -> Result<Vec<String>> {
        let mut rep = Replayer::start(&self.cx.store, &self.cfg, &lab(self.cx, &self.cfg, &self.s.id)?, false)?;
        let mut done = vec![];
        if targets.len() > 1 && !self.separate {
            done = self.recipe_attempt(&mut rep, targets)?;
            if done.is_empty() {
                self.say("the edits did not verify together; trying each on its own");
            }
        }
        if done.is_empty() {
            for f in targets {
                done.extend(self.recipe_attempt(&mut rep, std::slice::from_ref(f))?);
            }
        }
        Ok(done)
    }

    /// The functions that one attempt verified: all it edited, or none.
    fn recipe_attempt(&mut self, rep: &mut Replayer, targets: &[String]) -> Result<Vec<String>> {
        let mut a = new_attempt(self.cx, &mut self.s, Strategy::SameRecipe, targets.to_vec(), false)?;
        let ws = self.cx.store.workspace(&self.s.id, &a.id);
        a.focus.clear();
        for f in targets {
            let mut p = self.s.place(f);
            // As the edits before this one left the file.
            p["text"] = json!(p["file"].as_str().and_then(|file| std::fs::read_to_string(ws.join(file)).ok()));
            let r = match rep.call("apply_recipes", p, 120) {
                Ok(r) => r,
                Err(e) => {
                    self.notes.push(format!("{f}: no built-in edit: {e:#}"));
                    continue;
                }
            };
            let what: Vec<String> = crate::ops::recipe_texts(&r);
            let (Some(file), Some(text), false) = (r["file"].as_str(), r["text"].as_str(), what.is_empty()) else { continue };
            self.say(&format!("built-in edit of {f}: {}", what.join("; ")));
            std::fs::write(ws.join(file), text)?;
            a.notes.extend(what.iter().map(|w| format!("{f}: {w}")));
            a.focus.push(f.clone());
        }
        if a.focus.is_empty() {
            self.cx.store.drop_attempt(&mut self.s, &a.id)?;
            return Ok(vec![]);
        }
        self.cx.store.save_attempt(&self.s.id, &a)?;
        let focus = a.focus.clone();
        Ok(if self.verify(a)? == Decision::Verified { focus } else { vec![] })
    }

    /// Whether a verified gain is near what the function's share of the time
    /// allows, so that another way to speed it up has little to add.
    fn near_limit(&self, f: &str) -> bool {
        let verified = self.results.iter().filter(|(a, e)| e.conclusion.decision == Decision::Verified && a.focus.iter().any(|x| x == f));
        let gain = verified.flat_map(|(_, e)| &e.timings).map(|t| t.gain).fold(0.0, f64::max);
        self.s.targets.iter().any(|t| t.function == f && !t.unprofiled && 2.0 * gain >= est_max(t))
    }

    /// Whether to say why nothing was done about a function: next to a result, only if someone asked for it or it takes
    /// time of its own.
    fn worth_a_note(&self, f: &str, opts: &GoOpts) -> bool {
        let verified = self.results.iter().any(|(_, e)| e.conclusion.decision == Decision::Verified);
        !verified || !opts.focus.is_empty() || self.s.targets.iter().any(|t| t.function == f && (t.unprofiled || t.share >= 0.05))
    }

    // ---------------------------------------------------------------- same
    /// A same-language edit by the configured model, then by an agent.
    fn same(&mut self, f: &str, also: &[String], opts: &GoOpts) -> Result<bool> {
        let sid = self.s.id.clone();
        let mut focus = vec![f.to_string()];
        focus.extend(also.iter().cloned());
        let rounds = opts.rounds.clamp(1, 4);
        // 1. the configured model
        if self.cfg.ai.provider != "none" {
            if let Some(provider) = ai::provider(&self.cfg.ai, &self.cx.store.session_dir(&sid).join("ai"))? {
                let mut rep = Replayer::start(&self.cx.store, &self.cfg, &lab(self.cx, &self.cfg, &sid)?, false)?;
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
                    if let Err(e) = self.replace(&mut rep, &a, f, &code) {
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
        // 2. an external agent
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

    /// Put new source in the place of a function in an attempt's workspace.
    fn replace(&self, rep: &mut Replayer, a: &Attempt, f: &str, source: &str) -> Result<()> {
        let mut p = self.s.place(f);
        let path = self.cx.store.workspace(&self.s.id, &a.id).join(p["file"].as_str().unwrap_or_default());
        p["text"] = json!(std::fs::read_to_string(&path)?);
        p["source"] = json!(source);
        let r = rep.call("replace_function", p, 60)?;
        std::fs::write(path, r["text"].as_str().ok_or_else(|| anyhow!("replace_function: no text"))?)?;
        Ok(())
    }
}

pub fn go(cx: &Ctx, session: Option<&str>, opts: &GoOpts) -> Result<Response> {
    let cfg = cx.cfg()?;
    let _lock = cx.store.lock()?;
    let sid = cx.store.resolve_session(session)?;
    let mut s = cx.store.load_session(&sid)?;
    let mode = if opts.mode.is_empty() { "auto" } else { opts.mode.as_str() };
    let limit = if opts.limit == 0 { 3 } else { opts.limit };
    let has_editor = cfg.ai.provider != "none" || opts.agent.is_some();
    let mut focus: Vec<String> = if opts.focus.is_empty() {
        // The hottest that something can be done about here.
        let possible = |t: &&Target| {
            let edit = mode != "port" && (has_editor || t.recipe.is_some() && !opts.no_recipes);
            edit || mode != "same" && port_possible(&cfg, t) && t.within.is_empty()
        };
        let open: Vec<&Target> = s.targets.iter().filter(|t| !t.ported && (has_editor || t.recipe.is_some() || t.within.is_empty())).collect();
        let (first, last): (Vec<&Target>, Vec<&Target>) = open.into_iter().partition(possible);
        first.into_iter().chain(last).take(limit).map(|t| t.function.clone()).collect()
    } else {
        opts.focus.iter().map(|f| resolve_focus(&s, f)).collect::<Result<_>>()?
    };
    if focus.is_empty() {
        let (outcome, why) = if s.targets.is_empty() {
            ("needs-input", "no targets: the scan found no hot function that can be ported or has a built-in edit")
        } else {
            ("ready", "every hot function the scan found is ported already")
        };
        let mut r = Response::new("go", outcome, format!("{why} (see `bfa context`, or pass --focus)"));
        r.act("See what the scan found", "read", "bfa_context", json!({"session": sid}));
        if s.targets.is_empty() {
            r.act_by_hand(&s);
        }
        r.session = Some(sid);
        r.data = json!({"attempts": [], "notes": []});
        return Ok(r);
    }
    let mut also: Vec<String> = opts.also.iter().map(|f| resolve_focus(&s, f)).collect::<Result<_>>()?;
    add_targets(cx, &cfg, &mut s, &mut focus)?;
    add_targets(cx, &cfg, &mut s, &mut also)?;
    let mut run = Run { cx, cfg: cfg.clone(), s, results: vec![], kept: vec![], notes: vec![], separate: opts.separate, runs: opts.runs };
    let mut done: Vec<String> = vec![];
    if mode != "port" && !opts.no_recipes {
        let fit: Vec<String> = focus.iter().filter(|f| run.s.targets.iter().any(|t| &t.function == *f && t.recipe.is_some())).cloned().collect();
        if !fit.is_empty() {
            done.extend(run.recipes(&fit)?);
        }
    }
    if mode != "same" {
        let wanted = |t: &Target| t.native && (t.within.is_empty() || !opts.focus.is_empty());
        let native = |f: &&String| cfg.native.enabled && run.s.targets.iter().any(|t| &t.function == *f && wanted(t));
        let eligible: Vec<String> = focus.iter().filter(native).filter(|f| !done.contains(f) || !run.near_limit(f)).cloned().collect();
        if !eligible.is_empty() {
            done.extend(run.port(&eligible)?);
        }
        let left = focus.iter().filter(|f| mode == "port" && !eligible.contains(f) && run.worth_a_note(f, opts));
        let notes: Vec<String> = left.map(|f| format!("{f}: {}", no_port(&run.s.targets, f))).collect();
        run.notes.extend(notes);
    }
    if mode != "port" && has_editor {
        for f in &focus {
            if !done.contains(f) && run.same(f, &also, opts)? {
                done.push(f.clone());
            }
        }
    }
    let left: Vec<&String> = focus.iter().filter(|f| mode != "port" && run.worth_a_note(f, opts)).collect();
    for f in left {
        let tried = run.results.iter().any(|(a, _)| a.focus.contains(f)) || run.kept.contains(f) || run.notes.iter().any(|n| n.starts_with(&format!("{f}: ")));
        if !tried {
            let port = if mode == "auto" { format!("; {}", no_port(&run.s.targets, f)) } else { String::new() };
            run.notes.push(format!("{f}: no built-in edit applies{port}; `bfa prepare --focus` makes a workspace for an edit by hand"));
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
    if best.is_none() && !run.results.is_empty() {
        run.notes.extend(run.s.baselines.iter().filter_map(Baseline::slow_start));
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

/// Why a function is not ported.
fn no_port(targets: &[Target], f: &str) -> String {
    let target = targets.iter().find(|t| t.function == f);
    if let Some(t) = target.filter(|t| t.native && !t.within.is_empty()) {
        return format!("goes with the port of {}", t.within.join(", "));
    }
    let why = target.and_then(|t| t.native_reason.clone());
    let why = why.unwrap_or_else(|| "[native] enabled is off in bfa.toml".into());
    format!("not eligible for a native port ({})", why.lines().next().unwrap_or(""))
}

#[cfg(test)]
mod tests {
    #[test]
    fn why_a_function_is_not_ported() {
        let target = |name: &str, native: bool, within: &[&str], why: Option<&str>| super::Target {
            native,
            within: within.iter().map(|x| x.to_string()).collect(),
            native_reason: why.map(Into::into),
            function: name.into(),
            ..Default::default()
        };
        let targets =
            [target("m.dot", true, &["m.solve"], None), target("m.text", false, &[], Some("line 3: a dict\nmore")), target("m.off", false, &[], None)];
        let why = |f: &str| super::no_port(&targets, f);
        assert_eq!(why("m.dot"), "goes with the port of m.solve");
        assert_eq!(why("m.text"), "not eligible for a native port (line 3: a dict)");
        assert_eq!(why("m.off"), "not eligible for a native port ([native] enabled is off in bfa.toml)");
    }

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
