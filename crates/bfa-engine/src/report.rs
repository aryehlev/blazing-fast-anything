//! Human-readable evidence: terminal text, Markdown and HTML reports.

use crate::model::{Attempt, Evidence, Session};
use bfa_core::CheckStatus;
use std::fmt::Write as _;

fn first_line(s: &str) -> &str {
    s.lines().next().unwrap_or("")
}

/// Compact evidence listing for the terminal and MCP text results.
pub fn evidence_text(ev: &Evidence, details: bool) -> String {
    let mut t = String::new();
    let c = &ev.conclusion;
    let _ = writeln!(
        t,
        "verdict: {}{} ({} {:.1}s)",
        c.decision.as_str(),
        c.level.map(|l| format!(" — verification level {l}")).unwrap_or_default(),
        ev.id,
        ev.seconds
    );
    for r in &c.reasons {
        let _ = writeln!(t, "  • {r}");
    }
    let _ = writeln!(t, "checks:");
    for ch in &ev.checks {
        if !details && ch.status == CheckStatus::NotRun && !ch.required {
            continue;
        }
        let d = if details { ch.detail.clone() } else { first_line(&ch.detail).chars().take(140).collect() };
        let _ = writeln!(t, "  {:<8} {:<44} {d}", ch.label(), ch.name);
    }
    if let Some(p) = &ev.planted {
        let _ = writeln!(
            t,
            "planted bugs: {}/{} caught{}{}",
            p.caught,
            p.planted,
            if p.in_program.is_empty() { "" } else { " by the program's output and tests" },
            if p.uncaught.is_empty() { String::new() } else { format!(" (missed: {})", p.uncaught.join("; ")) }
        );
        if !p.equivalent.is_empty() {
            let _ = writeln!(t, "  replaced as likely equivalent (no check tells them apart): {}", p.equivalent.join("; "));
        }
    }
    for n in &ev.native {
        let used = match (n.calls, n.fallbacks) {
            (Some(c), Some(f)) => format!(", {}/{c} calls native", c - f.min(c)),
            _ => String::new(),
        };
        let _ = writeln!(
            t,
            "native {}: {}{used}{}",
            n.function,
            n.level.map(|l| l.to_string()).unwrap_or_else(|| "not verified".into()),
            n.kernel_speedup.as_ref().map(|s| format!(", kernel {s}")).unwrap_or_default()
        );
    }
    for tm in &ev.timings {
        let mem = match (tm.memory_original_kb, tm.memory_trial_kb) {
            (Some(a), Some(b)) => format!(", peak memory {a} → {b} KiB"),
            _ => String::new(),
        };
        let _ = writeln!(t, "timing {}: {} [{:?}]{mem}", tm.workload, tm.describe(), tm.speed);
    }
    t
}

pub fn markdown(s: &Session, a: &Attempt, ev: &Evidence, patch: &[u8]) -> String {
    let mut t = String::new();
    let c = &ev.conclusion;
    let _ = writeln!(t, "# BFA report — attempt {} ({})\n", a.id, c.decision.as_str());
    let _ = writeln!(t, "| | |\n|---|---|");
    let _ = writeln!(t, "| Project | `{}` |", s.root);
    let _ = writeln!(t, "| Session | `{}` (snapshot `{}`) |", s.id, &s.base_commit[..s.base_commit.len().min(12)]);
    let _ = writeln!(t, "| Strategy | {} |", a.strategy.as_str());
    let _ = writeln!(t, "| Focus | {} |", a.focus.iter().map(|f| format!("`{f}`")).collect::<Vec<_>>().join(", "));
    let _ = writeln!(t, "| Verdict | **{}** |", c.decision.as_str());
    let _ = writeln!(t, "| Verification level | {} |", c.level.map(|l| l.to_string()).unwrap_or_else(|| "—".into()));
    let _ = writeln!(t, "| Patch | {} file(s), sha256 `{}` |\n", ev.changed.len(), &ev.patch_sha[..16]);
    let _ = writeln!(t, "## Why\n");
    for r in &c.reasons {
        let _ = writeln!(t, "- {r}");
    }
    if !ev.timings.is_empty() {
        let _ = writeln!(t, "\n## Timing (interleaved original / control / trial)\n");
        let _ = writeln!(
            t,
            "| Workload | Runs | Original | Control | Trial | Gain [95% CI] | Bar | Noise | Peak memory | Result |\n|---|---|---|---|---|---|---|---|---|---|"
        );
        for tm in &ev.timings {
            let mem = match (tm.memory_original_kb, tm.memory_trial_kb) {
                (Some(a), Some(b)) => format!("{a} → {b} KiB"),
                _ => "—".into(),
            };
            let _ = writeln!(
                t,
                "| {} | {} | {:.4}s | {:.4}s | {:.4}s | {:.2}x [{:.2}–{:.2}] | {:.2}x | {:.1}% | {mem} | {:?} |",
                tm.workload,
                tm.runs_text(),
                tm.original_s,
                tm.control_s,
                tm.trial_s,
                tm.gain,
                tm.gain_low,
                tm.gain_high,
                tm.threshold,
                tm.noise * 100.0,
                tm.speed
            );
        }
    }
    let _ = writeln!(t, "\n## Checks\n\n| Check | Result | Detail |\n|---|---|---|");
    for ch in &ev.checks {
        let _ = writeln!(t, "| {}{} | {} | {} |", ch.name, if ch.required { " *" } else { "" }, ch.label(), first_line(&ch.detail).replace('|', "\\|"));
    }
    let _ = writeln!(t, "\n`*` required: a required check that cannot run rejects the attempt.");
    if let Some(p) = &ev.planted {
        let by = match (p.in_program.is_empty(), p.in_program.join("`, `")) {
            (true, _) => "the replay cases".to_string(),
            (false, f) => format!("the checks (for `{f}`: the program's output and its tests, as the calls cannot be replayed)"),
        };
        let _ = writeln!(t, "\n## Planted bugs\n\n{}/{} planted bugs were caught by {by}.", p.caught, p.planted);
        for u in &p.uncaught {
            let _ = writeln!(t, "- missed: {u}");
        }
        for u in &p.equivalent {
            let _ = writeln!(t, "- replaced as likely equivalent (no check tells it apart): {u}");
        }
    }
    if !ev.native.is_empty() {
        let _ = writeln!(t, "\n## Native kernels\n\n| Function | Level | Calls handled natively | Kernel microbenchmark |\n|---|---|---|---|");
        for n in &ev.native {
            let used = match (n.calls, n.fallbacks) {
                (Some(c), Some(f)) => format!("{}/{c}", c - f.min(c)),
                _ => "—".into(),
            };
            let _ = writeln!(
                t,
                "| `{}` | {} | {used} | {} |",
                n.function,
                n.level.map(|l| l.to_string()).unwrap_or_else(|| "—".into()),
                n.kernel_speedup.clone().unwrap_or_else(|| "—".into())
            );
        }
    }
    let text = String::from_utf8_lossy(patch);
    let shown: String = text.lines().take(400).collect::<Vec<_>>().join("\n");
    let _ = writeln!(t, "\n## Patch\n\n```diff\n{shown}\n```");
    if text.lines().count() > 400 {
        let _ = writeln!(t, "\n(truncated; `bfa diff --attempt {}` shows all of it)", a.id);
    }
    t
}

fn esc(s: &str) -> String {
    s.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;")
}

/// A self-contained HTML rendering of the Markdown report.
pub fn html(md: &str) -> String {
    let mut body = String::new();
    let mut in_code = false;
    let mut in_table = false;
    for line in md.lines() {
        if line.starts_with("```") {
            body.push_str(if in_code { "</pre>\n" } else { "<pre>" });
            in_code = !in_code;
            continue;
        }
        if in_code {
            let class = if line.starts_with('+') && !line.starts_with("+++") {
                " class=add"
            } else if line.starts_with('-') && !line.starts_with("---") {
                " class=del"
            } else {
                ""
            };
            let _ = writeln!(body, "<span{class}>{}</span>", esc(line));
            continue;
        }
        if line.starts_with('|') {
            if line.starts_with("|---") {
                continue;
            }
            if !in_table {
                body.push_str("<table>\n");
                in_table = true;
            }
            let cells: Vec<String> = line.trim_matches('|').split(" | ").map(|c| format!("<td>{}</td>", esc(c.trim()))).collect();
            let _ = writeln!(body, "<tr>{}</tr>", cells.join(""));
            continue;
        } else if in_table {
            body.push_str("</table>\n");
            in_table = false;
        }
        if let Some(h) = line.strip_prefix("# ") {
            let _ = writeln!(body, "<h1>{}</h1>", esc(h));
        } else if let Some(h) = line.strip_prefix("## ") {
            let _ = writeln!(body, "<h2>{}</h2>", esc(h));
        } else if let Some(li) = line.strip_prefix("- ") {
            let _ = writeln!(body, "<li>{}</li>", esc(li));
        } else if !line.trim().is_empty() {
            let _ = writeln!(body, "<p>{}</p>", esc(line));
        }
    }
    if in_table {
        body.push_str("</table>\n");
    }
    format!(
        "<!DOCTYPE html>\n<html lang=en><head><meta charset=utf-8><title>BFA report</title><style>\
body{{font:15px/1.5 system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem;color:#1d1d1f}}\
table{{border-collapse:collapse;margin:1rem 0}}td{{border:1px solid #d0d0d7;padding:.3rem .6rem;vertical-align:top}}\
pre{{background:#f6f6f8;padding:1rem;overflow:auto;font-size:13px}}.add{{color:#116329}}.del{{color:#a40e26}}\
@media (prefers-color-scheme:dark){{body{{background:#161618;color:#e8e8ea}}pre{{background:#222226}}td{{border-color:#3a3a40}}.add{{color:#6fd38a}}.del{{color:#ff8b8b}}}}\
</style></head><body>\n{body}</body></html>\n"
    )
}
