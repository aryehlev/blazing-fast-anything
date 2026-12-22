//! `bfa` — BlazinglyFastAnything command line.
//!
//! ```text
//! bfa inspect | doctor | languages | init
//! bfa scan                      snapshot, clean runs, profile, capture → session
//! bfa context / plan            what is hot, what could work
//! bfa go [--port|--same|--auto] optimize automatically; every attempt verified
//! bfa prepare --focus F         workspace + brief for a hand or agent edit
//! bfa verify --attempt aN       fresh original/control/trial checkouts → verdict
//! bfa status | history | diff | report
//! bfa apply | undo              the only commands that touch your files
//! bfa mcp                       the same commands as an MCP server
//! bfa tune                      build-flag search for compiled projects
//! ```

use anyhow::Result;
use bfa_engine::adapter::shell_words;
use bfa_engine::go::{go, GoOpts};
use bfa_engine::mcp;
use bfa_engine::ops::{self, Ctx, Response};
use clap::{Args, Parser, Subcommand};
use std::path::PathBuf;
use std::sync::Arc;

#[derive(Parser)]
#[command(name = "bfa", version, about = "BlazinglyFastAnything: make programs faster, proven equivalent", long_about = None)]
struct Cli {
    /// Project root.
    #[arg(short = 'C', long = "project", global = true, default_value = ".")]
    project: PathBuf,
    /// Configuration file (default: <project>/bfa.toml).
    #[arg(long, global = true)]
    config: Option<PathBuf>,
    /// Print the structured result as JSON.
    #[arg(long, global = true)]
    json: bool,
    /// Short output: summary and next actions only.
    #[arg(long, global = true)]
    compact: bool,
    /// No progress messages on stderr.
    #[arg(short, long, global = true)]
    quiet: bool,
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Args, Clone, Default)]
struct Sel {
    /// Session id (default: the latest).
    #[arg(long)]
    session: Option<String>,
    /// Attempt id, e.g. a1 (default: the latest).
    #[arg(long)]
    attempt: Option<String>,
}

#[derive(Args, Clone, Default)]
struct Mode {
    /// Native ports only.
    #[arg(long, conflicts_with_all = ["same", "auto"])]
    port: bool,
    /// Same-language changes only.
    #[arg(long, conflicts_with = "auto")]
    same: bool,
    /// Built-in edits, then ports, then a model or agent if there is one (default).
    #[arg(long)]
    auto: bool,
}

impl Mode {
    fn name(&self) -> &'static str {
        if self.port {
            "port"
        } else if self.same {
            "same"
        } else {
            "auto"
        }
    }
}

#[derive(Subcommand)]
enum Cmd {
    /// Describe the project, configuration and sessions.
    Inspect,
    /// Check git, Python, the assembler, state directory, config and AI credentials.
    Doctor,
    /// Supported languages and strategies.
    Languages,
    /// Write a starter bfa.toml.
    Init {
        #[arg(long)]
        force: bool,
    },
    /// Freeze a snapshot, run workloads cleanly, profile, rank, capture calls.
    Scan {
        /// Skip call capture (faster; replay evidence will be missing).
        #[arg(long)]
        quick: bool,
        /// Rank every profiled function, not only those above min_share.
        #[arg(long)]
        whole: bool,
        /// Custom profiler command (JSON protocol on stdin/stdout).
        #[arg(long)]
        profile_command: Option<String>,
        /// Maximum number of targets.
        #[arg(long, default_value_t = 0)]
        limit: usize,
    },
    /// Show a session, a focus function or an attempt's evidence.
    Context {
        #[arg(long)]
        session: Option<String>,
        /// module.function or file.py::function
        #[arg(long)]
        focus: Option<String>,
        #[arg(long)]
        attempt: Option<String>,
        #[arg(long)]
        details: bool,
    },
    /// Rank strategies for the hot functions.
    Plan {
        #[arg(long)]
        session: Option<String>,
        #[arg(long)]
        focus: Vec<String>,
        #[command(flatten)]
        mode: Mode,
    },
    /// Create a workspace and brief for editing the focus functions.
    Prepare {
        #[arg(long)]
        session: Option<String>,
        #[arg(long, required = true)]
        focus: Vec<String>,
        /// Scaffold a native port (bfa_native/ with a seed kernel).
        #[arg(long)]
        port: bool,
    },
    /// Verify an attempt's patch and conclude verified / rejected / inconclusive.
    Verify {
        #[command(flatten)]
        sel: Sel,
        /// Timing rounds (default from [proof]).
        #[arg(long)]
        runs: Option<usize>,
    },
    /// Optimize automatically; every attempt is verified.
    Go {
        #[arg(long)]
        session: Option<String>,
        #[arg(long)]
        focus: Vec<String>,
        /// Extra functions a same-language edit may change.
        #[arg(long)]
        also: Vec<String>,
        #[command(flatten)]
        mode: Mode,
        /// One attempt per kernel instead of one bundle.
        #[arg(long)]
        separate: bool,
        /// Skip the built-in edits in the program's own language.
        #[arg(long)]
        no_recipes: bool,
        /// Number of top targets (default 3).
        #[arg(long, default_value_t = 0)]
        limit: usize,
        /// External agent: gets BRIEF.md on stdin and edits the workspace (its cwd).
        /// `claude` and `codex` run those CLIs with file tools limited to the workspace.
        #[arg(long)]
        agent: Option<String>,
        /// Feedback rounds for model or agent edits (1-4).
        #[arg(long, default_value_t = 1)]
        rounds: usize,
        #[arg(long)]
        runs: Option<usize>,
    },
    /// Attempts of a session and their verdicts.
    Status {
        #[arg(long)]
        session: Option<String>,
    },
    /// All sessions of this project.
    History,
    /// Show an attempt's patch.
    Diff {
        #[command(flatten)]
        sel: Sel,
    },
    /// Write Markdown, JSON and HTML reports for an attempt.
    Report {
        #[command(flatten)]
        sel: Sel,
    },
    /// Install a verified attempt into the project.
    Apply {
        #[command(flatten)]
        sel: Sel,
        #[arg(long)]
        no_build: bool,
        #[arg(long)]
        force: bool,
    },
    /// Restore the files an applied attempt changed.
    Undo {
        #[command(flatten)]
        sel: Sel,
        #[arg(long)]
        force: bool,
    },
    /// The behavioural contract a native kernel must satisfy.
    Contract {
        function: String,
        #[arg(long)]
        session: Option<String>,
    },
    /// Build-flag tuning for compiled projects ([tune] in bfa.toml).
    Tune,
    /// Serve every command as an MCP tool over stdio, bound to this project.
    Mcp {
        /// Print a client configuration (json: mcpServers, toml: mcp_servers) instead of serving.
        #[arg(long, value_parser = ["json", "toml"])]
        print_config: Option<String>,
    },
}

fn main() {
    // Internal: the guard harness runs each kernel in a child process of its own.
    let args: Vec<std::ffi::OsString> = std::env::args_os().collect();
    if args.len() == 3 && args[1] == "__guard" {
        std::process::exit(bfa_engine::harness::guard_main(std::path::Path::new(&args[2])));
    }
    bfa_engine::harness::guard_with_this_process();
    // It turns kernels off in ported programs: BFA decides itself which of its runs have them.
    std::env::remove_var("BFA_DISABLE");
    let cli = Cli::parse();
    match run(&cli) {
        Ok(r) => {
            if cli.json {
                println!("{}", serde_json::to_string_pretty(&r).unwrap_or_default());
            } else {
                print!("{}", mcp::text_of(&r, cli.compact));
            }
        }
        Err(e) => {
            if cli.json {
                println!("{}", serde_json::json!({"schema": ops::SCHEMA, "outcome": "error", "summary": format!("{e:#}")}));
            } else {
                eprintln!("error: {e:#}");
            }
            std::process::exit(1);
        }
    }
}

fn run(cli: &Cli) -> Result<Response> {
    if let Cmd::Mcp { print_config } = &cli.cmd {
        if let Some(f) = print_config {
            print!("{}", mcp::config_snippet(&cli.project, cli.config.as_deref(), f)?);
            std::process::exit(0);
        }
        mcp::serve(&cli.project, cli.config.as_deref(), cli.compact)?;
        std::process::exit(0);
    }
    let quiet = cli.quiet;
    let log: Arc<dyn Fn(&str) + Send + Sync> = Arc::new(move |m: &str| {
        if !quiet {
            eprintln!("{m}");
        }
    });
    let cx = Ctx::new(&cli.project, cli.config.as_deref(), log)?;
    match &cli.cmd {
        Cmd::Inspect => ops::inspect(&cx),
        Cmd::Doctor => ops::doctor(&cx),
        Cmd::Languages => Ok(ops::languages()),
        Cmd::Init { force } => ops::init(&cx, *force),
        Cmd::Scan { quick, whole, profile_command, limit } => {
            ops::scan(&cx, &ops::ScanOpts { quick: *quick, whole: *whole, profile_command: profile_command.as_deref().map(shell_words), limit: *limit })
        }
        Cmd::Context { session, focus, attempt, details } => ops::context(&cx, session.as_deref(), focus.as_deref(), attempt.as_deref(), *details),
        Cmd::Plan { session, focus, mode } => ops::plan(&cx, session.as_deref(), focus, mode.name()),
        Cmd::Prepare { session, focus, port } => ops::prepare(&cx, session.as_deref(), focus, *port),
        Cmd::Verify { sel, runs } => ops::verify(&cx, sel.session.as_deref(), sel.attempt.as_deref(), *runs),
        Cmd::Go { session, focus, also, mode, separate, no_recipes, limit, agent, rounds, runs } => go(
            &cx,
            session.as_deref(),
            &GoOpts {
                mode: mode.name().into(),
                focus: focus.clone(),
                also: also.clone(),
                separate: *separate,
                no_recipes: *no_recipes,
                limit: *limit,
                agent: agent.as_deref().map(bfa_engine::go::agent_command),
                rounds: *rounds,
                runs: *runs,
            },
        ),
        Cmd::Status { session } => ops::status(&cx, session.as_deref()),
        Cmd::History => ops::history(&cx),
        Cmd::Diff { sel } => ops::diff(&cx, sel.session.as_deref(), sel.attempt.as_deref()),
        Cmd::Report { sel } => ops::report(&cx, sel.session.as_deref(), sel.attempt.as_deref()),
        Cmd::Apply { sel, no_build, force } => ops::apply(&cx, sel.session.as_deref(), sel.attempt.as_deref(), !no_build, *force),
        Cmd::Undo { sel, force } => ops::undo(&cx, sel.session.as_deref(), sel.attempt.as_deref(), *force),
        Cmd::Contract { function, session } => ops::contract(&cx, session.as_deref(), function),
        Cmd::Tune => ops::tune(&cx),
        Cmd::Mcp { .. } => unreachable!(),
    }
}
