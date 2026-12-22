//! MCP server over stdio (newline-delimited JSON-RPC 2.0).
//!
//! Every tool maps to one command in [`crate::ops`] and returns the same
//! structured [`Response`](crate::ops::Response) as `bfa <command> --json`,
//! both as `structuredContent` and as text.
//!
//! The server is bound to the project it was started in for its whole life:
//! no tool takes a project path, so a client cannot point it at another
//! directory's `bfa.toml` (whose workloads would run). It never launches an
//! external editor either: in an agent client the agent itself edits the
//! workspace `bfa_prepare` returns. Progress goes to stderr, and also as
//! `notifications/progress` when the call carries a progress token.

use crate::go::{go, GoOpts};
use crate::ops::{self, Ctx, Response};
use anyhow::{anyhow, Result};
use serde_json::{json, Value as J};
use std::io::{BufRead, Write};
use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

const PROTOCOLS: &[&str] = &["2025-06-18", "2025-03-26", "2024-11-05"];

fn s(desc: &str) -> J {
    json!({"type": "string", "description": desc})
}
fn b(desc: &str) -> J {
    json!({"type": "boolean", "description": desc})
}
fn n(desc: &str) -> J {
    json!({"type": "integer", "minimum": 0, "description": desc})
}
fn list(desc: &str) -> J {
    json!({"type": "array", "items": {"type": "string"}, "description": desc})
}

/// (name, description, read_only, properties)
pub fn tools() -> Vec<(&'static str, &'static str, bool, J)> {
    let session = s("Session id (default: the latest)");
    let attempt = s("Attempt id such as a1 (default: the latest)");
    let mut v = vec![
        ("bfa_inspect", "Describe the project, its bfa.toml, workloads and sessions. Changes nothing.", true, json!({})),
        ("bfa_doctor", "Check git, Python, the C toolchain, state directory, config and AI credentials.", true, json!({})),
        ("bfa_languages", "List supported languages and strategies.", true, json!({})),
        ("bfa_init", "Write a starter bfa.toml in the project (refuses to overwrite unless force).", false, json!({"force": b("Overwrite an existing bfa.toml")})),
        ("bfa_scan", "Freeze a snapshot of the project, run every workload cleanly, profile, rank hot functions and capture real calls for replay. Starts a session.", false,
            json!({"quick": b("Skip call capture (faster, thinner evidence)"), "whole": b("Rank every profiled function, not only those above min_share"),
                   "profile_command": list("argv of a custom profiler (reads {version, workload} on stdin, prints {functions: [...]})"), "limit": n("Maximum targets (default 8)")})),
        ("bfa_context", "Show a session: baselines, ranked targets with estimated limits, a focus function's source and captured calls, or an attempt's evidence.", true,
            json!({"session": session, "focus": s("module.function or file.py::function"), "attempt": attempt, "details": b("Full check details and source")})),
        ("bfa_plan", "Rank strategies (native port, same-language) for the hot functions.", true,
            json!({"session": session, "focus": list("Limit to these functions"), "port": b("Native ports only"), "same": b("Same-language only")})),
        ("bfa_prepare", "Create an attempt workspace and BRIEF.md for your own edit of the focus functions; with port, scaffold bfa_native/ with a seed kernel. Edit only inside the returned workspace, then call bfa_verify.", false,
            json!({"session": session, "focus": list("Functions the attempt may change"), "port": b("Scaffold a native port")})),
        ("bfa_verify", "Verify an attempt's patch in fresh original/control/trial checkouts and conclude verified / rejected / inconclusive.", false,
            json!({"session": session, "attempt": attempt, "runs": n("Timing rounds (default from [proof])")})),
        ("bfa_go", "Optimize automatically: built-in edits of hot functions, then native ports (lab search + packaging), then the model configured in bfa.toml; every attempt is verified. For your own edit, use bfa_prepare instead.", false,
            json!({"session": session, "focus": list("Functions to work on (default: top targets)"), "also": list("Extra functions same-language edits may touch"),
                   "port": b("Native ports only"), "same": b("Same-language only"), "auto": b("Built-in edits, then ports, then the configured model (default)"),
                   "separate": b("One attempt per kernel instead of a bundle"), "no_recipes": b("Skip the built-in edits"), "limit": n("Number of top targets (default 3)"),
                   "rounds": n("Feedback rounds for edits by the configured model (1-4)"), "runs": n("Timing rounds")})),
        ("bfa_status", "Attempts of a session and their verdicts.", true, json!({"session": session})),
        ("bfa_history", "All sessions of the project.", true, json!({})),
        ("bfa_diff", "Show an attempt's patch (draftChanged when the workspace has unverified edits).", true, json!({"session": session, "attempt": attempt})),
        ("bfa_report", "Write Markdown, JSON and HTML reports for an attempt's latest verification.", true, json!({"session": session, "attempt": attempt})),
        ("bfa_apply", "Install a verified attempt into the project (checks the files still match the snapshot; keeps backups; builds native kernels).", false,
            json!({"session": session, "attempt": attempt, "no_build": b("Do not build the kernels of a port"), "force": b("Install even if not verified")})),
        ("bfa_undo", "Restore the files an applied attempt changed (refuses if they were edited since, unless force).", false,
            json!({"session": session, "attempt": attempt, "force": b("Overwrite later edits")})),
        ("bfa_contract", "Show the behavioural contract a native kernel for a function must satisfy.", true,
            json!({"session": session, "function": s("module.function")})),
    ];
    for (_, _, _, props) in v.iter_mut() {
        props["compact"] = b("Shorter result: summary, key data and next actions");
    }
    v
}

fn opt<'a>(a: &'a J, k: &str) -> Option<&'a str> {
    a.get(k).and_then(J::as_str).filter(|s| !s.is_empty())
}
fn flag(a: &J, k: &str) -> bool {
    a.get(k).and_then(J::as_bool).unwrap_or(false)
}
fn strs(a: &J, k: &str) -> Vec<String> {
    match a.get(k) {
        Some(J::Array(v)) => v.iter().filter_map(|x| x.as_str().map(str::to_string)).collect(),
        Some(J::String(s)) if !s.is_empty() => vec![s.clone()],
        _ => vec![],
    }
}
fn num(a: &J, k: &str) -> Option<usize> {
    a.get(k).and_then(J::as_u64).map(|x| x as usize)
}

/// Run one tool.
pub fn dispatch(cx: &Ctx, tool: &str, a: &J) -> Result<Response> {
    let session = opt(a, "session");
    match tool {
        "bfa_inspect" => ops::inspect(cx),
        "bfa_doctor" => ops::doctor(cx),
        "bfa_languages" => Ok(ops::languages()),
        "bfa_init" => ops::init(cx, flag(a, "force")),
        "bfa_scan" => ops::scan(
            cx,
            &ops::ScanOpts {
                quick: flag(a, "quick"),
                whole: flag(a, "whole"),
                profile_command: Some(strs(a, "profile_command")).filter(|v| !v.is_empty()),
                limit: num(a, "limit").unwrap_or(0),
            },
        ),
        "bfa_context" => ops::context(cx, session, opt(a, "focus"), opt(a, "attempt"), flag(a, "details")),
        "bfa_plan" => ops::plan(
            cx,
            session,
            &strs(a, "focus"),
            if flag(a, "port") {
                "port"
            } else if flag(a, "same") {
                "same"
            } else {
                "auto"
            },
        ),
        "bfa_prepare" => ops::prepare(cx, session, &strs(a, "focus"), flag(a, "port")),
        "bfa_verify" => ops::verify(cx, session, opt(a, "attempt"), num(a, "runs")),
        "bfa_go" => go(
            cx,
            session,
            &GoOpts {
                mode: if flag(a, "port") {
                    "port"
                } else if flag(a, "same") {
                    "same"
                } else {
                    "auto"
                }
                .into(),
                focus: strs(a, "focus"),
                also: strs(a, "also"),
                separate: flag(a, "separate"),
                no_recipes: flag(a, "no_recipes"),
                limit: num(a, "limit").unwrap_or(0),
                agent: None,
                rounds: num(a, "rounds").unwrap_or(1),
                runs: num(a, "runs"),
            },
        ),
        "bfa_status" => ops::status(cx, session),
        "bfa_history" => ops::history(cx),
        "bfa_diff" => ops::diff(cx, session, opt(a, "attempt")),
        "bfa_report" => ops::report(cx, session, opt(a, "attempt")),
        "bfa_apply" => ops::apply(cx, session, opt(a, "attempt"), !flag(a, "no_build"), flag(a, "force")),
        "bfa_undo" => ops::undo(cx, session, opt(a, "attempt"), flag(a, "force")),
        "bfa_contract" => ops::contract(cx, session, opt(a, "function").ok_or_else(|| anyhow!("function is required"))?),
        other => Err(anyhow!("unknown tool {other}")),
    }
}

pub fn text_of(r: &Response, compact: bool) -> String {
    let mut t = format!("[{}] {}\n", r.outcome, r.summary);
    if !compact && !r.text().is_empty() {
        t.push('\n');
        t.push_str(r.text());
        if !t.ends_with('\n') {
            t.push('\n');
        }
    }
    if !r.actions.is_empty() {
        t.push_str("\nnext:\n");
        for a in &r.actions {
            t.push_str(&format!("  {} — {} ({})\n", a.title, a.argv.join(" "), a.effect));
        }
    }
    t
}

fn tool_result(r: Result<Response>, compact: bool) -> J {
    match r {
        Ok(resp) => {
            let mut structured = serde_json::to_value(&resp).unwrap_or(J::Null);
            if compact {
                if let Some(d) = structured.get_mut("data").and_then(J::as_object_mut) {
                    d.remove("text");
                }
            }
            json!({"content": [{"type": "text", "text": text_of(&resp, compact)}], "structuredContent": structured, "isError": false})
        }
        Err(e) => json!({"content": [{"type": "text", "text": format!("error: {e:#}")}], "isError": true}),
    }
}

/// A client configuration that starts this binary for `root` (`json`:
/// `mcpServers`, as Claude Code's `.mcp.json`; `toml`: `mcp_servers`).
pub fn config_snippet(root: &Path, config: Option<&Path>, format: &str) -> Result<String> {
    let exe = std::env::current_exe()?;
    let root = root.canonicalize()?;
    let mut args = vec!["-C".to_string(), root.display().to_string()];
    if let Some(c) = config {
        let c = if c.is_absolute() { c.to_path_buf() } else { root.join(c) };
        args.extend(["--config".to_string(), c.display().to_string()]);
    }
    args.push("mcp".into());
    let q = |x: &str| serde_json::to_string(x).unwrap_or_default();
    Ok(match format {
        "json" => serde_json::to_string_pretty(&json!({"mcpServers": {"bfa": {"command": exe, "args": args}}}))? + "\n",
        "toml" => {
            format!("[mcp_servers.bfa]\ncommand = {}\nargs = [{}]\n", q(&exe.display().to_string()), args.iter().map(|x| q(x)).collect::<Vec<_>>().join(", "))
        }
        other => return Err(anyhow!("unknown config format {other} (json or toml)")),
    })
}

pub fn serve(root: &Path, config: Option<&Path>, compact: bool) -> Result<()> {
    let root = root.canonicalize()?;
    let out = Arc::new(Mutex::new(std::io::stdout()));
    let send = |out: &Mutex<std::io::Stdout>, v: &J| -> std::io::Result<()> {
        let mut o = out.lock().unwrap_or_else(|e| e.into_inner());
        writeln!(o, "{v}")?;
        o.flush()
    };
    let stderr_log: Arc<dyn Fn(&str) + Send + Sync> = Arc::new(|m: &str| eprintln!("{m}"));
    let stdin = std::io::stdin();
    for line in stdin.lock().lines() {
        let line = line?;
        if line.trim().is_empty() {
            continue;
        }
        let req: J = match serde_json::from_str(&line) {
            Ok(v) => v,
            Err(e) => {
                send(&out, &json!({"jsonrpc": "2.0", "id": null, "error": {"code": -32700, "message": format!("parse error: {e}")}}))?;
                continue;
            }
        };
        let id = req.get("id").cloned();
        let method = req.get("method").and_then(J::as_str).unwrap_or("");
        let params = req.get("params").cloned().unwrap_or(json!({}));
        let result: Result<J, (i64, String)> = match method {
            "initialize" => {
                let asked = params.get("protocolVersion").and_then(J::as_str).unwrap_or(PROTOCOLS[0]);
                let v = if PROTOCOLS.contains(&asked) { asked } else { PROTOCOLS[0] };
                Ok(json!({
                    "protocolVersion": v,
                    "capabilities": {"tools": {"listChanged": false}},
                    "serverInfo": {"name": "bfa", "title": "BlazinglyFastAnything", "version": env!("CARGO_PKG_VERSION")},
                    "instructions": "Start with bfa_inspect, then bfa_scan (it runs the project's workloads). bfa_go tries the built-in strategies; for your own change, bfa_prepare a workspace, edit only inside it, then bfa_verify. Only bfa_apply and bfa_undo change the user's files: call them only when the user asked for that. Follow each result's `actions`."
                }))
            }
            "notifications/initialized" | "notifications/cancelled" => continue,
            "ping" => Ok(json!({})),
            "tools/list" => Ok(json!({"tools": tools().into_iter().map(|(name, desc, ro, props)| json!({
                "name": name,
                "description": desc,
                "inputSchema": {"type": "object", "properties": props, "additionalProperties": false},
                "annotations": {"readOnlyHint": ro, "destructiveHint": matches!(name, "bfa_apply" | "bfa_undo"), "openWorldHint": false},
            })).collect::<Vec<_>>()})),
            "tools/call" => {
                let name = params.get("name").and_then(J::as_str).unwrap_or("").to_string();
                let args = params.get("arguments").cloned().unwrap_or(json!({}));
                if !tools().iter().any(|t| t.0 == name) {
                    Err((-32602, format!("unknown tool {name}")))
                } else {
                    let log = match params.get("_meta").and_then(|m| m.get("progressToken")).cloned() {
                        Some(token) => {
                            let out = out.clone();
                            let n = AtomicU64::new(0);
                            Arc::new(move |m: &str| {
                                eprintln!("{m}");
                                let m = m.trim();
                                if !m.is_empty() {
                                    let k = n.fetch_add(1, Ordering::Relaxed) + 1;
                                    let note = json!({"jsonrpc": "2.0", "method": "notifications/progress",
                                                      "params": {"progressToken": token, "progress": k, "message": m}});
                                    let _ = send(&out, &note);
                                }
                            }) as Arc<dyn Fn(&str) + Send + Sync>
                        }
                        None => stderr_log.clone(),
                    };
                    let r = Ctx::new(&root, config, log).and_then(|cx| dispatch(&cx, &name, &args));
                    Ok(tool_result(r, compact || flag(&args, "compact")))
                }
            }
            m if id.is_none() => {
                let _ = m;
                continue;
            }
            other => Err((-32601, format!("method not found: {other}"))),
        };
        let resp = match result {
            Ok(r) => json!({"jsonrpc": "2.0", "id": id, "result": r}),
            Err((code, message)) => json!({"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": message}}),
        };
        send(&out, &resp)?;
    }
    Ok(())
}
