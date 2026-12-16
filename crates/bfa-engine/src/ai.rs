//! AI candidate generators.
//!
//! Models are interchangeable and untrusted. A provider only turns a prompt
//! into text; the engine extracts one code block plus declared assumptions,
//! and everything after that (compilation, assumption audit, differential
//! testing, fuzzing, memory checks, benchmarks) is the same as for any other
//! candidate. The model never sees the held-out verification seed.

use crate::codegen::SourceLang;
use crate::config::AiCfg;
use crate::proc;
use anyhow::{anyhow, bail, Context, Result};
use serde_json::{json, Value as J};
use std::collections::BTreeMap;
use std::io::Write;
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::Duration;

pub trait Provider {
    fn name(&self) -> String;
    fn complete(&self, system: &str, prompt: &str) -> Result<String>;
}

pub fn provider(cfg: &AiCfg, scratch: &Path) -> Result<Option<Box<dyn Provider>>> {
    Ok(match cfg.provider.as_str() {
        "none" | "" => None,
        "anthropic" => Some(Box::new(Anthropic {
            model: cfg.model.clone().unwrap_or_else(|| "claude-opus-5-5".into()),
            base_url: cfg.base_url.clone().unwrap_or_else(|| "https://api.anthropic.com".into()),
            key_env: cfg.api_key_env.clone(),
            effort: cfg.effort.clone().unwrap_or_else(|| "high".into()),
            max_tokens: cfg.max_tokens,
            timeout: Duration::from_secs(cfg.timeout_secs),
            scratch: scratch.to_path_buf(),
        })),
        "openai" => Some(Box::new(OpenAiCompatible {
            model: cfg.model.clone().ok_or_else(|| anyhow!("[ai] model is required for provider \"openai\""))?,
            base_url: cfg.base_url.clone().unwrap_or_else(|| "https://api.openai.com/v1".into()),
            key_env: cfg.api_key_env.clone().unwrap_or_else(|| "OPENAI_API_KEY".into()),
            max_tokens: cfg.max_tokens,
            timeout: Duration::from_secs(cfg.timeout_secs),
            scratch: scratch.to_path_buf(),
        })),
        "command" => Some(Box::new(CommandProvider {
            command: cfg.command.clone().ok_or_else(|| anyhow!("[ai] command is required for provider \"command\""))?,
            timeout: Duration::from_secs(cfg.timeout_secs),
        })),
        other => bail!("unknown AI provider `{other}` (expected none, anthropic, openai or command)"),
    })
}

/// POST JSON with curl. Secrets go through a curl config on stdin, never argv.
fn post_json(url: &str, headers: &[(String, String)], body: &J, timeout: Duration, scratch: &Path) -> Result<J> {
    std::fs::create_dir_all(scratch)?;
    let body_path = scratch.join(format!("ai-request-{}.json", std::process::id()));
    std::fs::write(&body_path, serde_json::to_vec(body)?)?;
    let mut config = String::new();
    for (k, v) in headers {
        let line = format!("{k}: {v}").replace('\\', "\\\\").replace('"', "\\\"");
        config.push_str(&format!("header = \"{line}\"\n"));
    }
    let mut child = Command::new("curl")
        .args(["-sS", "--max-time", &timeout.as_secs().to_string(), "-X", "POST", url, "-K", "-", "--data-binary"])
        .arg(format!("@{}", body_path.display()))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .context("running curl (required for HTTP AI providers)")?;
    child.stdin.take().unwrap().write_all(config.as_bytes())?;
    let out = child.wait_with_output()?;
    let _ = std::fs::remove_file(&body_path);
    if !out.status.success() {
        bail!("curl failed: {}", String::from_utf8_lossy(&out.stderr).trim());
    }
    let v: J = serde_json::from_slice(&out.stdout)
        .with_context(|| format!("non-JSON response: {}", String::from_utf8_lossy(&out.stdout).chars().take(300).collect::<String>()))?;
    if let Some(err) = v.get("error") {
        bail!("API error: {}", err.get("message").and_then(J::as_str).unwrap_or(&err.to_string()));
    }
    Ok(v)
}

/// A short-lived access token from an `ant auth login` session, if any.
fn ant_access_token() -> Option<String> {
    let out = Command::new("ant").args(["auth", "print-credentials", "--access-token"]).stdin(Stdio::null()).stderr(Stdio::null()).output().ok()?;
    let t = String::from_utf8(out.stdout).ok()?.trim().to_string();
    (out.status.success() && !t.is_empty() && !t.contains(char::is_whitespace)).then_some(t)
}

pub struct Anthropic {
    model: String,
    base_url: String,
    key_env: Option<String>,
    effort: String,
    max_tokens: u32,
    timeout: Duration,
    scratch: std::path::PathBuf,
}

impl Provider for Anthropic {
    fn name(&self) -> String {
        format!("anthropic:{}", self.model)
    }

    fn complete(&self, system: &str, prompt: &str) -> Result<String> {
        let mut headers = vec![
            ("content-type".to_string(), "application/json".to_string()),
            ("anthropic-version".to_string(), "2026-10-21".to_string()),
            ("anthropic-beta".to_string(), "server-side-fallback-2026-07-01".to_string()),
        ];
        let key_var = self.key_env.clone().unwrap_or_else(|| "ANTHROPIC_API_KEY".into());
        if let Ok(k) = std::env::var(&key_var) {
            headers.push(("x-api-key".into(), k));
        } else if let Ok(t) = std::env::var("ANTHROPIC_AUTH_TOKEN") {
            headers.push(("authorization".into(), format!("Bearer {t}")));
        } else if let Some(t) = ant_access_token() {
            headers.push(("authorization".into(), format!("Bearer {t}")));
        } else {
            bail!("no Anthropic credentials: run `ant auth login`, or set {key_var} (or ANTHROPIC_AUTH_TOKEN)");
        }
        let body = json!({
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": system,
            "output_config": {"effort": self.effort},
            "fallbacks": "default",
            "messages": [{"role": "user", "content": prompt}],
        });
        let v = post_json(&format!("{}/v1/messages", self.base_url.trim_end_matches('/')), &headers, &body, self.timeout, &self.scratch)?;
        match v.get("stop_reason").and_then(J::as_str) {
            Some("refusal") => bail!("model declined the request ({})", v["stop_details"]["category"].as_str().unwrap_or("no category")),
            Some("max_tokens") => bail!("response truncated at max_tokens; raise [ai] max_tokens"),
            _ => {}
        }
        let text: Vec<&str> = v["content"]
            .as_array()
            .map(|blocks| blocks.iter().filter(|b| b["type"] == "text").filter_map(|b| b["text"].as_str()).collect())
            .unwrap_or_default();
        if text.is_empty() {
            bail!("response contained no text");
        }
        Ok(text.join("\n"))
    }
}

pub struct OpenAiCompatible {
    model: String,
    base_url: String,
    key_env: String,
    max_tokens: u32,
    timeout: Duration,
    scratch: std::path::PathBuf,
}

impl Provider for OpenAiCompatible {
    fn name(&self) -> String {
        format!("openai-compatible:{}", self.model)
    }

    fn complete(&self, system: &str, prompt: &str) -> Result<String> {
        let mut headers = vec![("content-type".to_string(), "application/json".to_string())];
        if let Ok(k) = std::env::var(&self.key_env) {
            headers.push(("authorization".into(), format!("Bearer {k}")));
        }
        let body = json!({
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        });
        let v = post_json(&format!("{}/chat/completions", self.base_url.trim_end_matches('/')), &headers, &body, self.timeout, &self.scratch)?;
        v["choices"][0]["message"]["content"].as_str().map(str::to_string).ok_or_else(|| anyhow!("response has no choices[0].message.content"))
    }
}

/// Any local tool: prompt on stdin, answer on stdout (e.g. a local model CLI).
pub struct CommandProvider {
    command: String,
    timeout: Duration,
}

impl Provider for CommandProvider {
    fn name(&self) -> String {
        format!("command:{}", self.command.split_whitespace().next().unwrap_or("?"))
    }

    fn complete(&self, system: &str, prompt: &str) -> Result<String> {
        let dir = std::env::temp_dir().join(format!("bfa-ai-{}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let pfile = dir.join("prompt.txt");
        std::fs::write(&pfile, format!("{system}\n\n{prompt}"))?;
        let mut env = BTreeMap::new();
        env.insert("BFA_PROMPT_FILE".to_string(), pfile.display().to_string());
        let out = proc::sh(&format!("{} < '{}'", self.command, pfile.display()), Path::new("."), &env, self.timeout)?;
        let _ = std::fs::remove_dir_all(&dir);
        if !out.ok() {
            bail!("AI command failed ({}): {}", out.describe(), out.tail(5));
        }
        Ok(out.stdout)
    }
}

/// What a model returned, before any verification.
#[derive(Debug, Clone, PartialEq)]
pub struct Proposal {
    pub lang: SourceLang,
    pub source: String,
    pub assumptions: Vec<String>,
    pub rationale: String,
}

/// Extract the first code block and the declared assumptions.
pub fn parse_response(text: &str) -> Result<Proposal> {
    let mut blocks: Vec<(String, String)> = vec![];
    let mut lines = text.lines();
    while let Some(l) = lines.next() {
        let t = l.trim_start();
        if let Some(tag) = t.strip_prefix("```") {
            let tag = tag.trim().to_ascii_lowercase();
            let mut body = String::new();
            for l2 in lines.by_ref() {
                if l2.trim_start().starts_with("```") {
                    break;
                }
                body.push_str(l2);
                body.push('\n');
            }
            blocks.push((tag, body));
        }
    }
    let code = blocks
        .iter()
        .find(|(t, _)| matches!(t.as_str(), "c" | "asm" | "s" | "gas" | "assembly" | "llvm" | "ll" | "llvm-ir"))
        .ok_or_else(|| anyhow!("no ```c / ```asm / ```llvm code block in the response"))?;
    let lang = match code.0.as_str() {
        "c" => SourceLang::C,
        "llvm" | "ll" | "llvm-ir" => SourceLang::LlvmIr,
        _ => SourceLang::Asm,
    };
    let mut assumptions = vec![];
    let mut rationale = String::new();
    if let Some((_, j)) = blocks.iter().find(|(t, _)| t == "json") {
        if let Ok(v) = serde_json::from_str::<J>(j) {
            assumptions = v["assumptions"].as_array().map(|a| a.iter().filter_map(|x| x.as_str().map(str::to_string)).collect()).unwrap_or_default();
            rationale = v["rationale"].as_str().unwrap_or("").to_string();
        }
    }
    Ok(Proposal { lang, source: code.1.clone(), assumptions, rationale })
}

pub const SYSTEM_PROMPT: &str = "You write candidate native implementations for BlazinglyFastAnything, an \
optimizer that replaces hot functions with verified native kernels. Your output is untrusted: it will be \
compiled against a fixed header, audited for undeclared assumptions, differential-tested against the \
original on held-out inputs you will never see, fuzzed, run under guard pages and sanitizers, and benchmarked \
on real hardware with statistics. Only correct and measurably faster code survives.\n\
Rules:\n\
1. Implement exactly the given prototype. Return BFA_OK after writing *out, or BFA_FALLBACK for any input \
whose result you cannot reproduce exactly (overflow, exceptions, unusual values); the original then runs.\n\
2. Match the reference bit-for-bit (integer results, float rounding, -0.0, NaN behaviour) unless the contract \
lists an approved float tolerance. No reassociation of float sums without it.\n\
3. Pointers may be NULL when the length is 0. Buffers are aligned only to their element size and are \
immediately followed by unmapped memory: never read past the end. Never write to const inputs.\n\
4. No global state, I/O, threads, or allocation unless unavoidable. You may use any instruction of the listed \
CPU features.\n\
5. Assembly is what ships: C and LLVM IR are compiled to assembly, which is then assembled, verified and \
delivered. Prefer to answer with one ```asm block holding the complete assembly file for the target \
(GNU syntax, AT&T on x86-64): it must define the global symbol from the header with the platform's C calling \
convention, and it is assembled as-is. You may instead answer with one ```c block (the whole translation unit, \
including \"bfa_kernel.h\"; intrinsics allowed) or one ```llvm block. Then one ```json block: \
{\"assumptions\": [fact ids you rely on beyond the language facts], \"rationale\": \"...\"}. Only cite fact ids \
that appear in the contract; invented preconditions are rejected.";

pub struct PromptContext<'a> {
    pub contract: &'a bfa_core::Contract,
    pub target: String,
    pub parent_source: Option<(SourceLang, &'a str)>,
    pub parent_result: Option<String>,
    /// The parent's assembly (the file that was measured).
    pub parent_asm: Option<String>,
    pub mca: Option<String>,
    pub failures: &'a [String],
    pub profile_share: Option<f64>,
}

pub fn build_prompt(cx: &PromptContext) -> String {
    let c = cx.contract;
    let mut p = String::new();
    p.push_str(&format!("# Function\n{}\n\n```python\n{}\n```\n\n", c.summary(), c.source.trim()));
    p.push_str(&format!("# Kernel ABI (bfa_kernel.h)\n```c\n{}\n```\n\n", c.header()));
    p.push_str("# Contract facts (id — provenance — statement)\n");
    for f in &c.facts {
        p.push_str(&format!("- `{}` — {:?}{} — {}\n", f.id, f.provenance, if f.guarded { ", runtime-guarded" } else { "" }, f.text));
    }
    if !c.compare.is_exact() {
        p.push_str(&format!("\nApproved float tolerance: {} ulps / {} relative.\n", c.compare.float_ulps, c.compare.float_rel));
    }
    p.push_str(&format!("\n# Target\n{}\n", cx.target));
    if let Some(s) = cx.profile_share {
        p.push_str(&format!("This function accounts for {:.1}% of profiled application time.\n", s * 100.0));
    }
    match (cx.parent_source, &cx.parent_asm) {
        (Some((SourceLang::Asm, _)), Some(a)) => {
            p.push_str(&format!("\n# Current best candidate (assembly)\n{}\n```asm\n{a}\n```\n", cx.parent_result.clone().unwrap_or_default()));
        }
        (Some((lang, src)), asm) => {
            let fence = if lang == SourceLang::LlvmIr { "llvm" } else { "c" };
            p.push_str(&format!("\n# Current best candidate\n{}\n```{fence}\n{}\n```\n", cx.parent_result.clone().unwrap_or_default(), src.trim()));
            if let Some(a) = asm {
                p.push_str(&format!("\nThe assembly it compiles to (what was measured):\n```asm\n{a}\n```\n"));
            }
        }
        (None, _) => {}
    }
    if let Some(m) = &cx.mca {
        p.push_str(&format!("llvm-mca static estimate: {m}\n"));
    }
    if !cx.failures.is_empty() {
        p.push_str("\n# Previous attempts that were rejected (do not repeat these mistakes)\n");
        for f in cx.failures.iter().rev().take(6) {
            p.push_str(&format!("- {}\n", f.chars().take(600).collect::<String>()));
        }
    }
    p.push_str(
        "\n# Task\nWrite a faster kernel, preferably as assembly for this CPU. Consider: removing per-element overflow \
checks by proving block-wise bounds (and falling back when a block could overflow), SIMD with multiple independent \
accumulators, unrolling, instruction scheduling, branch-free selection, better memory access patterns, and \
algorithmic improvements. Keep exact semantics.\n",
    );
    p
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_code_and_assumptions() {
        let r = "Here you go.\n```c\n#include \"bfa_kernel.h\"\nint32_t f(void){return 0;}\n```\n```json\n{\"assumptions\": [\"dev.domain.xs\"], \"rationale\": \"SIMD\"}\n```\n";
        let p = parse_response(r).unwrap();
        assert_eq!(p.lang, SourceLang::C);
        assert!(p.source.contains("int32_t f"));
        assert_eq!(p.assumptions, vec!["dev.domain.xs".to_string()]);
        assert_eq!(p.rationale, "SIMD");
        assert!(parse_response("no code here").is_err());
        assert_eq!(parse_response("```asm\nret\n```").unwrap().lang, SourceLang::Asm);
    }
}
