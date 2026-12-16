# BlazinglyFastAnything (BFA)

Make existing programs faster, and keep a change only when the evidence says
it is both **behaviour-preserving** and **measurably faster** on your real
workload.

BFA follows the working model of
[fast-anything](https://github.com/EL4CTEO/fast-anything):

1. Freeze a snapshot of the project.
2. Profile it.
3. Make each optimization an *attempt* with its own workspace and patch.
4. Verify the patch in fresh checkouts next to an untouched control.
5. Let a small, pure function decide the verdict.

Your files change only when you `apply` a verified attempt, and `undo` puts
them back. On top of that model BFA adds its own strategy, the **native
port**: it moves a hot function into a native kernel, and the kernel is
**assembly**. `kernel.s` is what gets searched (compiler flags, then edits
of the assembly itself), checked against a behavioural contract, shipped in
`bfa_native/` and verified like any other patch; no C kernel ships. The
instructions that were measured are the instructions that run. Each kernel
records its architecture and the instruction-set extensions its instructions
use, read from the assembly itself, so a CPU without them keeps the original
code.

Like fast-anything, BFA is meant to be driven from **Claude Code**: it ships
as a plugin with an MCP server and skills (see
[Use it in Claude Code](#use-it-in-claude-code)). The same commands work from
a terminal.

```
$ bfa -C examples/python-kernels scan
  function                                  self   total est. max    replay  native
  kernels.close_pairs                      44.9%   70.3%    3.37x  128+32    port (exact lowering)

$ bfa -C examples/python-kernels go
  gen1 063fdf03 lowering+asm:align32 [-O2]          V3 55.43x [95% CI 54.15x–57.40x, ...]
  gen1 35389706 lowering+asm:sched1 [-O2]           V3 54.85x [95% CI 52.93x–55.56x, ...]
  assembly edits: 5 tried, 5 correct, 1 clearly faster than the kernel they edit
  lab winner f7c3b7d5 lowering+flags [-O3] at V3 Memory-safe
[verified] attempt a1 verified at V4 Integrated: bids 2.03x
a1   port:lowering  verified      V4 Integrated bids 2.03x  kernels.close_pairs
       bids: 2.03x [95% CI 1.93x–2.07x] vs bar 1.04x (noise 3.6%), 7 runs: 0.1674s → 0.0825s

$ bfa -C examples/python-dedupe go
[verified] attempt a1 verified at V4 Integrated: catalog 2.85x
a1   same:recipe    verified      V4 Integrated catalog 2.85x  catalog.unique_tags
       catalog: 2.85x [95% CI 2.53x–3.32x] vs bar 1.14x (noise 14.4%), 7 runs: 0.1890s → 0.0654s
```

(One run each on a shared 4-core cloud VM with CPython 3.13 and clang 18;
lab lines abridged. The figures are whole-program times, including
interpreter start-up. "est. max" is the Amdahl limit derived from the
profiler's share; deterministic profiling distorts shares, so a rewrite can
beat it, as the dedupe example does. In the port run, one assembly edit
beat the kernel it edited, but the compiler's `-O3` assembly was faster in
the final timing, so that `kernel.s` shipped.)

## Use it in Claude Code

Install the binary, then the plugin:

```sh
cargo install --path crates/bfa-cli      # puts `bfa` on PATH (the Python adapter is built in)
```

```
/plugin install bfa --marketplace aryehlev/blazing-fast-anything
```

On Claude Code older than 2.1.275, use two steps instead:
`/plugin marketplace add aryehlev/blazing-fast-anything`, then
`/plugin install bfa@blazing-fast-anything`. Then ask in your project, for
example: *"Find what makes `python3 report.py` slow and make it faster."*

The plugin adds the `bfa` MCP server (17 tools, `bfa_inspect` …
`bfa_contract`) and four skills that teach Claude the loop:

| Skill | Used when |
|---|---|
| `bfa:profile` | finding the bottleneck: inspect, scan, read the targets and context, plan |
| `bfa:optimize` | a same-language fix: built-in recipes via `bfa_go`, or `bfa_prepare` → Claude edits the workspace → `bfa_verify` → revise on rejection |
| `bfa:port` | a native kernel: contract, lab search via `bfa_go`, or a hand edit of `kernel.s` |
| `bfa:verify` | judging, explaining, applying or undoing an attempt |

Claude is the editor. It edits the workspace that `bfa_prepare` returns with
its own file tools, under your normal Claude Code permissions. The MCP
server:

* is bound to the project Claude Code starts it in, and no tool takes
  another path;
* never launches another program as an editor;
* reports progress on long calls;
* changes your files only through `bfa_apply` and `bfa_undo`, which are
  marked destructive. The skills call them only when you ask.

Without the plugin:

* `claude mcp add bfa -- bfa mcp` gives the tools without the skills.
* `bfa mcp --print-config json` prints an `.mcp.json` entry pinned to this
  binary and project. `--print-config toml` prints an `mcp_servers` entry
  for clients that use TOML.

## From a terminal

```sh
cargo build --release && export PATH="$PWD/target/release:$PATH"
cd your-project
bfa init                 # writes bfa.toml: workloads, tests, proof settings
bfa doctor               # python, compilers, sanitizers, git
bfa scan                 # snapshot + baselines + profile + captured calls
bfa plan                 # strategies per hot function, ranked
bfa go                   # try them; every attempt is verified
bfa diff                 # review the verified patch
bfa apply                # install it (checks your files still match the snapshot)
bfa undo                 # restore exactly what apply changed
```

Or work by hand, or with any coding agent:

```sh
bfa prepare --focus catalog.unique_tags        # a workspace + BRIEF.md
$EDITOR ~/.bfa/v1/<project>/sessions/<id>/attempts/a1/workspace/catalog.py
bfa verify                                      # rejected / inconclusive / verified, with reasons
bfa go --same --agent claude --rounds 3        # or codex, or any command: BRIEF.md on stdin, feedback between rounds
```

`--agent claude` runs `claude -p` in the attempt's workspace, with its file
tools limited to Read, Edit, Write, Glob and Grep. `--agent codex` runs
`codex exec --sandbox workspace-write`. Any other value is run as a command.
The agent needs its own login, and it sends the brief to its provider.

`--json` turns every command into one structured result. Each result
carries `schema`, `action`, `outcome`, `summary`, `session`, `attempt`,
`data`, and `actions`: the next steps, each with its tool, arguments and
equivalent command line.

### Commands

| Command | What it does | Changes |
|---|---|---|
| `inspect`, `doctor`, `languages` | configuration, environment, supported languages | nothing |
| `init [--force]` | write `bfa.toml` | `bfa.toml` |
| `scan [--quick] [--whole] [--profile-command CMD] [--limit N]` | new session: snapshot, baseline runs, profile, targets, captured calls | BFA state only |
| `context [--focus F] [--attempt A] [--details]` | a session, one function (source, calls) or one attempt's evidence | nothing |
| `plan [--focus F…] [--port\|--same\|--auto]` | ranked strategies | nothing |
| `prepare --focus F… [--port]` | an attempt workspace (with a `bfa_native/` scaffold for `--port`) and `BRIEF.md` | BFA state only |
| `verify [--attempt A] [--runs N]` | the full verification below | BFA state only |
| `go [--port\|--same\|--auto] [--focus F] [--also G] [--separate] [--no-recipes] [--agent CMD] [--rounds N]` | automatic attempts | BFA state only |
| `status`, `history`, `diff`, `report` | attempts and verdicts, sessions, the patch (`draftChanged` if the workspace has unverified edits), Markdown/JSON/HTML report | nothing |
| `apply [--no-build] [--force]` | install a verified attempt; backups kept | **project files** |
| `undo [--force]` | restore what `apply` changed (refuses if you edited those files since) | **project files** |
| `contract F` | the behavioural contract a native kernel must meet | nothing |
| `tune` | build-flag search for any project with build/test/bench commands (see `examples/c-tune`) | nothing (works in a copy) |
| `mcp [--print-config json\|toml]` | MCP server over stdio, bound to the project; or print a client configuration | — |

State lives under `$BFA_HOME` (default `~/.bfa`), never in your project. A
writer lock serialises commands that change state; reads never wait.

## Strategies

| Strategy | Where the change comes from |
|---|---|
| `port:lowering` | exact, deterministic lowering of the Python function (checked int64 arithmetic, Python floor/modulo semantics, CPython float algorithms; anything else returns `BFA_FALLBACK`), generated as assembly by the compiler, then a search over compiler flags and edits of that assembly |
| `port:search` | the native lab: a beam search over the lowering, your hand-written kernels (`[[kernel]] candidates`: `.s`), assembly-level edits of the best kernel, and kernels a model writes in assembly (it sees the parent's assembly), repaired with the counterexamples of rejected ones |
| `same:recipe` | built-in, behaviour-preserving rewrites (today: ordered de-duplication through a set, with a list fallback once an unhashable item appears) |
| `same:editor` | the configured model rewrites the function, with verification feedback between rounds |
| `same:agent` | any external agent command; it edits the workspace and gets the verdict's reasons in the next brief |
| `manual` | `prepare`, edit, `verify` |

`go --auto` (the default) tries a port where the function is portable, and
the same-language strategies otherwise. Ports of several functions are
bundled into one attempt. If the bundle does not verify, BFA retries each
kernel on its own.

### How the lab searches assembly

Every candidate is a `kernel.s`, and the kernel object is assembled from it
alone. The lowering reaches assembly through the C compiler: BFA lowers the
function to C internally and runs `clang -S` on it, so the compiler is the
code generator. That C is an intermediate step, like LLVM IR inside clang;
it is not kept, shipped or meant to be edited. Each generation, the best
kernel's assembly is mutated:

* **loop alignment**: the head of every loop is aligned to 16, 32 or 64
  bytes (x86-64 and AArch64);
* **scheduling** (x86-64, AT&T syntax): adjacent instructions inside the
  innermost loop are swapped when a conservative def/use model finds them
  independent. The model tracks register families, flags (and when they
  are dead) and memory: two loads may pass each other, nothing passes a
  store. It never moves control flow, calls, instructions with implicit
  operands, AVX-512 masking, gathers or MXCSR access, or anything it does
  not know.

Edits are untrusted like every other candidate and go through every gate.
An edit becomes a finalist only if its 95% CI lower bound beats the speedup
of the kernel it edits; otherwise the compiler's output is preferred. A
configured model must answer with a complete assembly file (C and LLVM IR
answers are rejected) and is shown the parent's assembly. `[native.search] asm_mutations` sets the number of edits
per generation (default 3; 0 turns them off).

### What a port looks like

A port patch adds plain source files and a short import hook. Nothing is
pre-built:

```
bfa_native/__init__.py                      runtime: checks the CPU, loads built kernels, falls back otherwise
bfa_native/build.py                         assembles every kernel and compiles its glue
bfa_native/kernels.json                     manifest: function, symbol, flags, provenance, target, contract hash
bfa_native/kernels/<symbol>/kernel.s        the kernel: the assembly that was verified, byte for byte
bfa_native/kernels/<symbol>/glue.c          generated CPython boundary glue (see below)
bfa_native/kernels/<symbol>/bfa_kernel.h    generated ABI header
bfa_native/kernels/<symbol>/contract.json   the contract the kernel was verified against
kernels.py                                  + `# --- bfa:native` hook block (delete it to turn ports off)
```

`kernel.s` starts with a comment saying what it needs and where it came
from, for example `Generated by clang 18.1.3 with -O2 from BFA's exact
lowering of the Python function`, and, for an edited kernel, `then edited at
the assembly level (align32)`. The manifest's `target` names the
architecture, the OS and the instruction-set extensions the assembly uses:

```json
"target": { "arch": "x86_64", "os": "linux", "features": ["avx", "avx2", "bmi1", "bmi2", "fma"] }
```

The extensions are read from the instructions themselves: every mnemonic and
register is matched against the baseline of the architecture (x86-64 with
SSE2 and x87; ARMv8.0 with FP and Advanced SIMD) and against tables of
extensions (SSE3 to SSE4.2, AVX, AVX2, FMA, F16C, BMI1/2, LZCNT, POPCNT,
MOVBE, ADX, AES, PCLMULQDQ, SHA, GFNI, VAES, ...; on AArch64 the dot
product, FP16, i8mm, BF16, RDM, CRC32, crypto, LSE atomics, RCpc, ...). The
scan is conservative. Any AVX-512 or SVE use (a `zmm`, mask, `z` or `p`
register, or an EVEX-only mnemonic) counts as needing every AVX-512 or SVE
extension of the CPU that verified the kernel. An instruction it does not
know, Intel syntax, or bytes placed in a code section (`.byte`, `.inst`)
count as needing every extension of that CPU. Its tables are tested against
the compiler: for kernels compiled at the baseline, `x86-64-v2/v3/v4`,
`-march=native` and several AArch64 targets, it must find nothing at the
baseline and never more than the flags enable. At import, the runtime checks
the target against `/proc/cpuinfo` (sysctl on macOS). On a CPU that lacks a
listed extension, or on another architecture or OS, the function stays
Python and `bfa_native.status()` reports `unsupported-cpu`. `build.py` skips
kernels for another platform.

To change a kernel, edit `kernel.s` and run `bfa verify`. Verification
audits the port again and reads the instructions: if `target.features` does
not list an extension they use, the port is rejected with the missing names.

`glue.c` is the one C file in a port, and it is generated, not a kernel. It
implements the CPython calling convention: it unpacks and type-checks the
arguments, enforces the contract's guards, calls the assembly and builds the
Python result, or calls the original function. It has to be compiled
against the headers of the Python that imports it (struct layouts and
macros differ between versions), so it ships as source and `build.py`
compiles it next to the assembled kernel. Verification regenerates it and
rejects a port whose `glue.c` differs.

The glue converts only arguments it can represent exactly. Anything else
(other types, ints beyond int64, inputs outside a developer domain, results
that would overflow or raise) goes to the original Python function, so the
envelope where native code runs is explicit. Set `BFA_DISABLE=1` to turn
every port off at run time, and call `bfa_native.status()` to see the calls
and fallbacks of each kernel.

## Verification

`bfa verify` runs in three fresh checkouts of the snapshot:

* **original**: the snapshot as it is;
* **control**: an identical copy, used to measure noise and nondeterminism;
* **trial**: the snapshot with the attempt's patch applied.

It then runs these checks:

1. **Scope.** Only the focus functions, private helpers they add, and
   `bfa_native/` may change. A module-level change, or an import hook without
   a port, is out of scope.
2. **Build.** `[checks] build`, then `bfa_native/build.py` for ports.
3. **Native.** The generated header, glue, names and flags are regenerated
   and must match. The kernel must be `kernel.s` for this machine's
   architecture and OS, and its `target.features` must cover what its
   instructions use (see above). Then every lab gate runs on the assembly
   of each kernel: assembly and ABI, assumption audit, guard-page harness,
   differential testing, edge cases and fuzzing, held-out cases, and
   exhaustive proof when the domain is finite. ASan/UBSan instrument
   compiler input, so they do not apply to `kernel.s`; the guard-page
   harness is the memory check for assembly.
4. **Tests.** `[checks] test` must pass on the original (otherwise the check
   is *unclear*) and on the trial.
5. **Replay.** Each focus function is called on several sets of inputs:
   * calls captured from the workload (including 20% held out from briefs and
     the lab);
   * type-preserving mutations of those calls;
   * for ports, contract edge cases and random cases.

   Original and trial outcomes (return value, argument mutations, exception
   type) must match. Ports must actually run natively. Then **planted bugs**
   (seeded mutants of the original) must be caught by the same cases. If a
   mutant survives, BFA probes it with a much larger corpus: a mutant the probe
   catches counts as *uncaught*, and one that nothing distinguishes is
   reported as likely equivalent and replaced.
6. **Workloads.** Exit status, stdout (minus `ignore_lines`), declared
   output files and state commands must match. A file the trial writes that
   the original does not is an error unless declared. Nondeterminism seen in
   the control makes the check *unclear* instead of failing.
7. **Timing.** Original, control and trial run in interleaved, shuffled
   rounds, and peak memory (VmHWM) is sampled. The speedup's 95% bootstrap CI
   must clear the bar `max(control noise, min_gain)`. A result that is too
   close to call is extended from `runs` to `max_runs` once.

The verdict is `bfa_core::conclude`, a pure function. It applies these rules
in order:

1. **rejected**: any check failed, or a required check did not run;
2. **rejected**: the change is not measurably faster than the bar, a
   workload got slower, or memory grew more than `max_memory_growth`;
3. **inconclusive**: the evidence is thin (an unclear check, an uncaught
   planted bug, or no passing correctness check);
4. **verified**: otherwise.

### Levels

The verdict also reports the level reached:

| Level | Earned by |
|---|---|
| V0 Builds | assembles and links against the generated ABI; exported symbol checked |
| V1 Differential | identical outcomes on random, captured and benchmark inputs |
| V2 Hardened | edge cases (boundaries, ±0.0, NaN, ±inf, empty, int64 limits) and fuzzing |
| V3 Memory-safe | guard-page harness on the assembled kernel (inputs flush against `PROT_NONE`, read-only inputs `mprotect`ed); during the search, ASan+UBSan also run on the lowering the compiler started from |
| V4 Integrated | project tests and/or replay pass in the trial checkout |
| V5 Proven | equivalent on every input of a finite declared domain (exhaustive enumeration) |

For ports, the level is the lowest across the kernels, and a port below
`[native] min_level` is inconclusive. Contracts, provenance and the
assumption audit are described in [docs/CONTRACTS.md](docs/CONTRACTS.md).

## Configuration

```toml
[project]
name = "shop"
language = "python"                 # or a command speaking the adapter protocol
min_share = "1%"                    # functions below this share of the profile are not targets

[[workload]]                        # one or more; each is timed and its output compared
name = "main"
run = ["python3", "workload.py"]
timeout = "120s"
ignore_lines = ["^elapsed"]
outputs = ["out/report.json"]

[checks]
build = ["make"]
test = ["python3", "-m", "pytest", "-q"]

[proof]
runs = 7
max_runs = 21
min_gain = "3%"
max_memory_growth = "15%"
planted_bugs = 3
fuzz = 64                           # generated replay cases per function
held_out = "20%"

[native]
enabled = true
cpu = "native"                      # or e.g. "x86-64-v3" for a portable build
min_level = "V3"
[native.search]
generations = 3
beam_width = 3
asm_mutations = 3                   # assembly-level edits of the best kernel per generation

[ai]
provider = "anthropic"              # none | anthropic | openai | command

[[kernel]]                          # developer-approved facts for one port
function = "kernels.collatz_steps"
candidates = ["candidates/collatz.s"]   # assembled as is
[kernel.domain.n]                   # enforced by the glue; enables V5 by enumeration
min = 1
max = 65536
```

### AI providers

Model output is treated like any other untrusted change: it goes through the
same verification.

* `anthropic` calls the Messages API (default model `claude-opus-5-5`,
  `effort = "high"`). It turns on server-side refusal fallbacks
  (`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`), so a
  declined request is retried on a fallback model instead of failing.
  Credentials: `ant auth login   # or set ANTHROPIC_API_KEY`. An
  `ANTHROPIC_AUTH_TOKEN` also works, and secrets go to curl on stdin, never on
  its command line.
* `openai` works with any OpenAI-compatible chat-completions endpoint
  (`base_url`, `model`, `api_key_env`).
* `command` runs any local tool, with the prompt on stdin.

Briefs and prompts never contain the held-out calls.

## Relationship to fast-anything

**Mirrored from fast-anything:**

* sessions over a frozen snapshot, with baselines, profile, targets and
  captured cases;
* attempts with their own workspace, patch and evidence;
* `diff`, `apply` (checks source hashes) and `undo` (checks installed bytes);
* the writer lock;
* verification in fresh original, control and trial checkouts, with the
  noise bar and automatic extension;
* the pure verdict function and its rule order;
* planted bugs (boundary, constant, off-by-one, arithmetic, logic and drop
  mutants, round-robin and seeded);
* a CLI and MCP server whose structured results carry next actions, with
  the server bound to one project and never launching a second editor;
* packaging as a Claude Code plugin: manifest, marketplace, `.mcp.json` and
  skills for profiling, same-language optimization, porting and
  verification;
* `--agent claude` and `--agent codex` presets.

**Added or changed by BFA:**

* one Rust binary, MCP server included;
* the native-port strategy: kernels ship as the verified assembly, found by
  a search over compiler flags and assembly-level edits, gated by CPU
  features at run time, with generated files regenerated and compared at
  verify time;
* contract-typed edge and random cases in the replay;
* survivor probing, so equivalent mutants do not count against a change;
* peak memory from VmHWM;
* V0–V5 levels next to the verdict;
* dicts and sets compared order-insensitively;
* per-kernel retry when a bundle fails.

## Limits

* Python is the only built-in language. Workloads in any language are timed
  and their output compared, and `--profile-command` can rank functions, but
  replay and ports need an adapter ([docs/ADAPTER_PROTOCOL.md](docs/ADAPTER_PROTOCOL.md)).
* Native ports cover numeric and byte kernels: lists of int or float, bytes,
  bytearray, and int, float or bool scalars.
* The assembly search is shallow. It covers loop alignment and the swaps of
  adjacent independent instructions in the innermost loop (x86-64 only), plus
  whatever a configured model writes. It is not a superoptimizer, and on
  simple loops the compiler's output usually wins.
* Assembly is checked by testing, not proven equivalent to the Python
  function. The gates are differential, edge, fuzz, held-out and guard-page
  testing, plus enumeration when the domain is finite. Guard pages catch
  reads and writes past the ends of the buffers, not every memory error
  inside them.
* The lowering reaches assembly through C: the compiler is BFA's code
  generator. A direct Python-to-assembly backend would remove that step.
* The instruction scan knows the common extensions. Anything it does not
  know makes a kernel require every extension of the verifying CPU, which is
  safe but narrows where it runs; AVX-512 and SVE are not told apart by
  sub-extension.
* A port carries assembly for the architecture and OS it was verified on.
  Other platforms run the original code. One port has no per-ISA variants
  yet, so a `-march=native` kernel runs only on CPUs with the extensions it
  uses. Set `[native] cpu = "x86-64-v3"` (or similar) for a portable kernel.
* The CPU check on macOS (sysctl names) is written but untested.
* There is one built-in same-language recipe. Beyond it, use a model, an
  agent or your own edit.
* On a noisy machine a real but small gain can come out *inconclusive*.
  That is deliberate: raise `runs` or `max_runs`, or quiet the machine.

## Repository layout

```
crates/bfa-core     trusted core: values, contracts, generators, comparison, statistics, verdict, levels
crates/bfa-engine   sessions/store, scan, verify, go, port packaging, native lab, adapters, AI, MCP, reports, tune
crates/bfa-cli      the `bfa` binary and end-to-end tests
adapters/python     Python adapter: profiling, capture, replay, planted bugs, recipes, lowering, glue, port runtime
examples/           python-kernels (port), python-dedupe (same-language), c-tune (build flags)
docs/               PLAN.md, ADAPTER_PROTOCOL.md, CONTRACTS.md
.claude-plugin/     Claude Code plugin manifest and marketplace
skills/             the plugin's skills: profile, optimize, port, verify
.mcp.json           starts `bfa mcp` for the plugin (and for Claude Code opened in this repo)
```

## Testing

```sh
cargo test --workspace     # unit tests + end-to-end (needs python3 with headers and a C compiler)
```

The end-to-end tests run the binary on private copies of the examples, each
with its own `BFA_HOME`:

* a port is verified, then applied, and the workload's output is unchanged
  with the kernel running natively. The search tried assembly edits, the
  patch ships `kernel.s` and no C kernel, and the manifest names this
  machine's architecture. The runtime refuses a kernel whose extensions the
  CPU lacks or that was built for another architecture. `undo` restores the
  project byte for byte;
* the same-language recipe is verified;
* a mock agent's first edit (`dict.fromkeys`, which breaks unhashable items)
  is rejected, and its second edit, made after the feedback, is verified;
* a hand-written x86-64 kernel (AVX instructions, and a loop that reads
  one element past the end) is rejected while the manifest claims only the
  baseline, with `avx` named as missing; once `avx` is declared, the
  guard-page harness rejects the over-read, and the rejected attempt cannot
  be applied;
* the MCP server lists its tools (none takes a project path or an agent),
  answers calls, sends increasing progress notifications on a long call,
  honours `compact`, and prints a client configuration;
* the plugin manifest, marketplace and `.mcp.json` agree, and every tool a
  skill names exists.
