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
**assembly**, written straight from the function's source: no C, no Rust and
no compiler in between. `kernel.s` is what gets searched (edits of the
assembly itself, and assembly a model writes), checked against a behavioural
contract, shipped in `bfa_native/` and verified like any other patch. The
glue that joins it to the language (a CPython extension, JNI, a Node-API
addon, ...) is generated assembly too. The instructions that were measured
are the instructions that run. Each kernel records its architecture and the
instruction-set extensions its instructions use, read from the assembly
itself, so a CPU without them keeps the original code.

Not every slow function needs a kernel: many search a list where a set would
do. BFA first tries built-in edits in the program's own language, which take
such work out of a loop, and verifies them the same way.

Ports work for Python, Ruby, JavaScript, PHP, Lua, R, Go, Java, C#, C, C++
and Rust (see [Languages](#languages)), edits for these and TypeScript.
[docs/COMPARISON.md](docs/COMPARISON.md) has the results of both tools on
fast-anything's own examples and on 24 programs of pyperformance.

Like fast-anything, BFA is meant to be driven from **Claude Code**: it ships
as a plugin with an MCP server and skills (see
[Use it in Claude Code](#use-it-in-claude-code)). The same commands work from
a terminal.

```
$ bfa -C examples/python-kernels scan
  function                                  self   total est. max    replay  options
  kernels.close_pairs                      61.6%   61.7%    2.61x  128+32    port (exact lowering)
  workload.main                            16.7%   99.3%  136.91x    1+0     same-language only
  kernels.count_eligible_bids               1.4%    1.4%    1.01x  128+32    port (exact lowering)
  kernels.scale_in_place                    1.1%    1.1%    1.01x  128+32    port (exact lowering)

$ bfa -C examples/python-kernels go
▶ kernels.close_pairs
  gen0 822d7cdf lowering                            V3 117.84x [95% CI 113.03x–123.52x, ...]
  gen0 3d1651e9 lowering:avx2                       V3 177.50x [95% CI 167.26x–178.57x, ...]
  gen1 ef6ac53e lowering:avx2+asm:align32           V3 179.21x [95% CI 171.41x–179.91x, ...]
  assembly edits: 4 tried, 4 correct, 1 clearly faster than the kernel they edit
  kernels needing avx avx2: 4 correct, 4 clearly faster than the best kernel that needs less
  lab winner 3d1651e9 lowering:avx2 at V3 Memory-safe
bundling 3 kernels into one attempt
[verified] attempt a1 verified at V4 Integrated: bids 2.33x
       bids: 2.33x [95% CI 2.29x–2.37x] vs bar 1.03x (noise 0.7%), the fastest of 7 runs: 0.1393s → 0.0598s

$ bfa -C examples/python-dedupe go
built-in edit of catalog.unique_tags: a set beside out answers the search in line 18 (growing-list)
[verified] attempt a1 verified at V4 Integrated: catalog 2.90x
       catalog: 2.90x [95% CI 2.87x–2.93x] vs bar 1.03x (noise 1.5%), 7 runs: 0.1414s → 0.0491s
```

(One run each on a shared 4-core cloud VM with CPython 3.13. Left out: `scan`
before the dedupe `go`, the lab's lines for the two smaller functions and some
others. The lab figures time the kernel against the Python function; the
verified figures are whole-program times, including interpreter start-up.
"est. max" is what the whole command could gain if the function took no time
at all. It is an estimate by the profile, so a result can be a little above
it. In the port run, the lowering's vectorized inner loop is about 120x the
Python function with two lanes (SSE2) and about 175x with four (AVX2). The
AVX2 kernel was clearly faster, so it shipped, needing `avx avx2`. Aligning
its loop did not make it clearly faster still. The whole program gains less
because the rest of it is still Python.)

## Languages

The engine knows no language. A language is a pack under `adapters/<name>/`
([docs/LANGUAGES.md](docs/LANGUAGES.md)); every pack lowers a function to
the same kernel assembly, and its boundary glue is generated assembly too.
No port ships a kernel or glue in C, C++ or Rust: the host language only
declares and calls them.

The rest of this page shows Python. The commands, the verification and the
layout of `bfa_native/` are the same everywhere; the runtime, the build
script and the glue are the language's own.

| Language | The kernel enters the program through |
|---|---|
| Python 3.11+ | a CPython extension written in assembly |
| Ruby 3.2+ | a Ruby extension written in assembly |
| JavaScript (Node.js 18+) | a Node-API addon written in assembly |
| PHP 8.2+ | a PHP extension written in assembly, registered through FFI (or loaded in `php.ini`) |
| Lua 5.4 | a Lua module written in assembly |
| R 4.1+ | `.Call` routines written in assembly |
| Go 1.19+ | images mapped at start-up and called by Go assembly (no cgo) |
| Java 17+ | JNI written in assembly, loaded by a generated runtime class |
| C# (.NET 8+) | P/Invoke to a library written in assembly, bound by a generated runtime class |
| C | a generated header holding the assembly, included by the source (no build-file change) |
| C++ | the same header, with `std::vector` and `std::span` parameters |
| Rust 1.85+ | `global_asm!` in the crate itself (no build script) |

Python functions need no type hints: BFA takes the types that every call of
the workload passed, and the glue runs the original for any other. Nor do
they have to be about plain numbers. A kernel can read and change the numbers
in objects, tuples, lists of lists and `array`s, and the functions, methods
and properties that it calls for them are worked in place. That is how
number-heavy Python is usually written: of the seven such programs in
pyperformance, six get 7 to 21 times faster
([results](docs/COMPARISON.md#programs-from-pyperformance)).

Every language has an example in `examples/<language>-kernels`. This is how
much faster the whole program gets with the port that BFA makes and verifies
(at V4) by itself, one run each on GitHub's machines:

| Example | Linux x86-64 | Linux AArch64 | macOS, Apple Silicon | macOS, Intel |
|---|---|---|---|---|
| Python | 2.4x | 2.5x | 2.3x | 2.1x |
| Ruby | 2.5x | 2.9x | 3.0x | 3.9x |
| JavaScript | 3.2x | 2.2x | 3.0x | 3.2x |
| PHP | 8.4x | 8.7x | 5.1x | 6.5x |
| Lua | 16x | 15x | 16x | 17x |
| R | 6.1x | 7.5x | 5.7x | 8.3x |
| Go | 6.6x | 2.4x | 2.9x | 4.3x |
| Java | 2.8x | 1.3x | 2.1x | 2.9x |
| C# | 3.2x | 2.7x | 3.2x | 4.9x |
| C | 5.3x | 1.6x | 2.2x | 4.6x |
| C++ | 5.2x | 1.6x | 2.1x | 3.6x |
| Rust | 1.8x | none | none | 2.4x |

AArch64's vectors hold two floats, not four, so the compiled languages gain
less there. The Rust compiler vectorizes that example's loop for AArch64 as
well as the kernel does: BFA finds nothing faster and installs nothing. What
each pack can lower, and what it declines, is listed in its adapter's
docstring.

### Where to run BFA

BFA works on copies of the folder you run it in. Run it in the folder that
holds everything the workload needs:

| Project | Folder, and what to know |
|---|---|
| Python | the project's root. The copies are not installed: code below `src/` needs `env = { PYTHONPATH = "src" }` in the workload. For a virtual environment, set `[project] python = ".venv/bin/python"` |
| Go | one module's folder, the one with `go.mod` |
| Rust | the workspace's root, or a crate that stands alone. In a workspace, function ids start with the name of the crate's library: `fast.kernels.dot` |
| Java | the root of all modules. Maven and Gradle builds stay as they are: a ported class finds `bfa_native/` above its class files or jar. Where you deploy only the jar, copy `bfa_native/` next to it, or point `-Dbfa.native.dir` at it |
| C# | the folder of one project (`.csproj`), whose program is the workload. A program that runs elsewhere finds `bfa_native/` above its own folder, or where `BfaNative.Directory` in its `runtimeconfig.json` says |
| C, C++ | the folder that holds all sources |
| Ruby, JavaScript, PHP, Lua, R | the package's root |

The copies have the packages that are installed in the project:
`node_modules/`, Composer's `vendor/`, `renv/library/` and `lua_modules/`.
They leave out what git ignores otherwise, virtual environments, build
products and secrets such as `.env`. If the program needs some of it, name it:
`[project] needs = ["data", ".env"]`. All of this is frozen with the snapshot
and copied, so that nothing the program does in a copy reaches the project.

A program may use several ported projects, even two versions of one library:
each function runs the kernel from its own project's `bfa_native/`.

## Use it in Claude Code

Install the binary, then the plugin:

```sh
cargo install --path crates/bfa-cli      # puts `bfa` on PATH (the language packs are built in)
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
bfa doctor               # the language's runtime, the assembler, git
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
writer lock serialises commands that change state; reads never wait. The
newest three sessions of a project keep their built copies of it; older ones
keep their evidence, attempts and backups, and copy the project again if you
go on with them.

## Strategies

| Strategy | Where the change comes from |
|---|---|
| `port:lowering` | exact, deterministic lowering of the function straight to assembly, with its language's semantics (for Python: checked int64 arithmetic, floor/modulo, CPython float algorithms; anything else returns `BFA_FALLBACK`), then a search over edits of that assembly |
| `port:search` | the native lab: a beam search over the lowering, your hand-written kernels (`[[kernel]] candidates`: `.s`), assembly-level edits of the best kernel, and kernels a model writes in assembly (it sees the parent's assembly), repaired with the counterexamples of rejected ones |
| `same:recipe` | built-in edits that take repeated work out of a loop (see below) |
| `same:editor` | the configured model rewrites the function, with verification feedback between rounds |
| `same:agent` | any external agent command; it edits the workspace and gets the verdict's reasons in the next brief |
| `manual` | `prepare`, edit, `verify` |

`go --auto` (the default) goes through them in this order:

1. the built-in edits that fit the hot functions;
2. ports of the functions that are portable, unless an edit came close to all
   that the function's share of the time allows;
3. the model or the agent, for functions that neither helped.

Several functions go into one attempt. If that does not verify, BFA tries each
on its own.

### Built-in edits

| Recipe | The loop | The edit | Languages |
|---|---|---|---|
| `growing-list` | searches a list before it appends to it: `if tag not in out: out.append(tag)` | a set beside the list answers the search | Python, Ruby, JavaScript, TypeScript, PHP, Go, Java, C#, C++, Rust |
| `fixed-list` | searches a list that it does not change: `allowed.includes(x)` | a set, made once before the loop, answers | JavaScript, TypeScript |
| `constant-object` | makes the same formatter or pattern every time: `new Intl.NumberFormat("en-US", …)` | it is made once, before the loop | JavaScript, TypeScript |

The recipes look at the structure of a function, not at its names, and offer
an edit only where they understand every mention of the list from its creation
to its last search. A list that another name, another function or a later
callback could reach is left alone. Where a language's sets compare differently
from its own `==` (NaN, `1` and `"1"`, `1` and `1.0`), the edit keeps such
values out of the set, or searches as before.

They take four things for granted:

* well-known methods do the well-known thing (`push`, `includes`, `size`);
* reading a property has no side effects;
* TypeScript's annotations are true;
* equal values have equal hashes, which every language with sets asks for.

An edit can go where a port cannot: a method, a closure, a generic function,
an ES module, and in every language but Python the script a program starts
with.

### How the lab searches assembly

Every candidate is a `kernel.s`, and the kernel object is assembled from it
alone. The lowering writes that assembly itself: it translates the
function's syntax tree into a small assembly IR (virtual registers,
linear-scan register allocation) and prints it for x86-64 (System V,
AT&T syntax) or AArch64 (AAPCS64), as ELF or Mach-O. No C, LLVM IR or
compiler is involved at any step; `cc` is only the assembler and linker
driver. The IR rotates loops, uses immediates, turns division and modulo by
constants into shifts and masks where Python's semantics allow it, and moves
loop-invariant work (constants, sign masks, loads in loops that store
nothing) out of loops.

Writing the assembly directly lets BFA do what a C compiler could not do
with the overflow checks and early exits that exact Python semantics put in
the C:

* **SIMD on exact semantics.** A loop that counts the float elements meeting
  a condition (`if lo < x <= hi: n += 1`, including `abs(xs[i] - xs[j]) <
  eps`) or rewrites each float element from itself and loop-invariant
  values (`xs[i] = xs[i] * k`) runs two lanes per instruction with SSE2 or
  Advanced SIMD, both baseline. Each lane does the same IEEE operation the
  scalar code would, comparisons keep Python's NaN rules, and the count is
  kept per lane and added once with an overflow check, so the result is
  identical. The leftover elements run through the scalar loop.
* **AVX2 when it earns its place.** Where this CPU has AVX2 and `[native]
  cpu` allows it, the lab also seeds an AVX2 lowering of the same function
  (`lowering:avx2`): four lanes per instruction in `ymm` registers, every
  other SSE instruction written in its VEX form, and `vzeroupper` before
  each call and return, so the code never mixes legacy SSE with dirty upper
  halves. It is only made for a function with a vector loop. It goes through
  every gate, and because it narrows the CPUs a port runs on, it ships only
  if its 95% CI lower bound beats the best correct kernel that needs fewer
  extensions.
* **No branch on data.** `if test: n += c` adds the test's 0 or 1 instead of
  branching, so random data costs no mispredictions.
* **Masked arithmetic.** In `E & M` (a constant `0 <= M < 2**63`) or
  `E % 2**k`, only the low bits of `E` matter, and the low bits of Python's
  exact `+ - * & | ^ ~ <<` depend only on the low bits of their operands. So
  `E` wraps without overflow checks, and below 32 bits a product is one
  32-bit multiply: still Python's exact result, and no fallback when `E`
  exceeds int64.

Each generation, the best kernel's assembly is mutated:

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
of the kernel it edits; otherwise the kernel it edits is kept. A configured
model must answer with a complete assembly file (C and LLVM IR answers are
rejected), and is shown the parent's assembly and the kernel ABI register
by register. `[native.search] asm_mutations` sets the number of edits
per generation (default 3; 0 turns them off).

### What a port looks like

A port patch adds plain source files and a short import hook. Nothing is
pre-built:

```
bfa_native/__init__.py                      runtime: checks the CPU, loads built kernels, falls back otherwise
bfa_native/build.py                         assembles every kernel and its glue, and links them
bfa_native/kernels.json                     manifest: function, symbol, provenance, target, contract hash
bfa_native/kernels/<symbol>/kernel.s        the kernel: the assembly that was verified, byte for byte
bfa_native/kernels/<symbol>/glue.s          generated CPython boundary glue, also assembly (see below)
bfa_native/kernels/<symbol>/contract.json   the contract the kernel was verified against
bfa_native/kernels/<symbol>/function.txt    the function it was verified for, as the ported file has it
kernels.py                                  + `# --- bfa:native` hook block (delete it to turn ports off)
```

After `bfa apply`, build the kernels on every machine that runs the code
(`python3 bfa_native/build.py` here; `apply` names the command for your
language). Until then, the original code runs.

`kernel.s` starts with a comment saying what it needs and where it came
from, for example `Written by BFA's lowering of the Python function,
straight to assembly`, and, for an edited kernel, `then edited at the
assembly level (align64)`. Then comes the kernel ABI, register by register:
which register holds each argument, where the status goes and what must be
preserved. The manifest's `target` names the architecture, the OS and the
instruction-set extensions the assembly uses:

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
clang's code generator, used only by those tests: for test programs compiled
at the baseline, `x86-64-v2/v3/v4`, `-march=native` and several AArch64
targets, it must find nothing at the baseline and never more than the flags
enable. At import, the runtime checks
the target: on Linux against `/proc/cpuinfo`, on macOS through sysctl
(`machdep.cpu.*` on Intel Macs, `hw.optional.*` on Apple Silicon), which the
glue calls itself, so no process is started. It asks only when a kernel
needs extensions beyond the baseline. On a CPU that lacks a listed
extension, or on another architecture or OS, the function stays Python and
`bfa_native.status()` reports `unsupported-cpu`. `build.py` skips kernels
for another platform.

Importing a port is cheap: the runtime imports only `importlib.machinery`
(no `json`, `re`, `subprocess` or `ctypes`). `build.py` writes the manifest
as a Python literal to `_build/_kernels.py`, with the exact `kernels.json` it
came from. The runtime uses it only while `kernels.json` is unchanged, so a
hand edit to `kernels.json` is always seen. On macOS the imports alone
would add a tenth to a small Python process's memory, and verification's
memory check would rightly reject the port. `build.py` also leaves the runtime
as bytecode in `__pycache__/`. Where Python may not write bytecode itself
(`PYTHONDONTWRITEBYTECODE=1`, as in many containers), every start would
otherwise compile the runtime again, for 4 ms and 1 MB.

To change a kernel, edit `kernel.s` and run `bfa verify`. Verification
audits the port again and reads the instructions: if `target.features` does
not list an extension they use, the port is rejected with the missing names.

`glue.s` is generated, not a kernel, and it is assembly as well: a small
extension module that implements the CPython calling convention. It checks
the arguments' exact types, converts them to the kernel ABI, enforces the
contract's guards, calls the kernel and builds the Python result, or calls
the original function. It needs no Python headers: it calls only functions
every CPython 3.11+ exports and reads three object layouts that have been
stable for a decade, and its `PyInit` checks those layouts on the running
interpreter and refuses to load (the function stays Python) if they differ.
On macOS it also has `sysctl(name)`, the runtime's way to read the CPU.
`build.py` assembles it next to the kernel and links the two. Verification
regenerates it and rejects a port whose `glue.s` differs, or whose
`__init__.py` or `build.py` is not the runtime BFA generates.

The glue converts only arguments it can represent exactly. Anything else
(other types, ints beyond int64, inputs outside a developer domain, results
that would overflow or raise) goes to the original Python function, so the
envelope where native code runs is explicit. Set `BFA_DISABLE=1` to turn
every port off at run time, and call `bfa_native.status()` to see the calls
and fallbacks of each kernel.

### Editing a ported function

A kernel stands for one text of its function, and for the constants, macros
and types it was verified with. Edit any of them, and the function runs its
own code from then on: there is nothing to remove or rebuild first, and no
moment at which the old kernel answers for the new code.
`bfa_native.status()` then says `edited since its kernel was verified`. Take
the edit back, and the kernel is used again.

To get a kernel for the new code, scan and port again:

```sh
bfa scan && bfa go --port        # measures your own code, not the kernels in use
bfa apply
```

Porting again replaces the hook and the kernel of the functions in focus and
leaves the other kernels as they are. If a function already has the best
kernel BFA finds for it, nothing changes, and `go` says `ported already`.

How a language notices the edit decides what else turns a kernel off:

| Language | The kernel is used while | So these run the original too |
|---|---|---|
| Python | the function compiles to the verified code, and so do the functions and methods that its kernel has built in | a second copy of a module, imported by another name or path; an object of a subclass |
| Ruby, PHP, Lua, R | its definition reads as verified (R: parses to the same function) | in Ruby, the older copy when a file is loaded again under a new module |
| JavaScript | the exported function's source text is the verified one | bundled or minified code; calls inside the module by the function's own name |
| Go | its text is the verified one; the ported file embeds itself in the binary (`go:embed`) for this | |
| Rust | its text is the verified one, compared at compile time | |
| Java | its bytecode is what `javac` makes of the verified text | classes from another compiler or rewritten (ProGuard, offline coverage), GraalVM native images, a second class loader (an application redeployed into a running server), a JVM started for a debugger |
| C# | its IL is what your SDK's compiler makes of the verified text, in Release or Debug | another compiler version, coverage tools, Native AOT, hot reload |
| C, C++ | the source file is the one `python3 bfa_native/build.py` last saw (`__TIMESTAMP__`), and the function's text is the verified one | every kernel in an edited file until `build.py` runs again; builds that redefine `__TIMESTAMP__` |

Constants the function reads are compared as values in every language. Where a
program can replace what the language itself provides, such as `math.sqrt` in
Python or `Float#abs` in Ruby, that is compared too, on every call. While
something else is in its place the original runs, and the kernel again
afterwards.

### What a program sees of a ported function

A ported function takes the place of the original, under its name and with
its arguments and results. Code that treats functions as values finds this:

| Language | A ported function |
|---|---|
| Python | is a built-in function: name, module, signature, docstring and pickling (`multiprocessing`) as before; no `__code__`, source, annotations or attributes. A function that has attributes is not ported |
| Ruby | has the same arity, so `method(:f)`, `&` and `curry` work; `parameters` gives no names, `source_location` is nil |
| JavaScript | has the same name, `length`, text (`toString()`) and attached properties |
| R | can be sent to worker processes, saved in a workspace, or installed in a package: it uses the kernels of the folder it was hooked in while they are there, and runs the R code where they are not |
| Lua | is a C function: `string.dump` refuses it |
| PHP, Go, Java, C#, C, C++, Rust | is the function itself, with a call to the kernel at its start |

Native code is only ever taken from the project's own `bfa_native/`. Java, C#
and R search for it at run time, and refuse a folder that every user of the
machine may write to, like one directly in `/tmp`.

## Verification

`bfa verify` runs in three fresh checkouts of the snapshot:

* **original**: the snapshot as it is;
* **control**: an identical copy, used to measure noise and nondeterminism;
* **trial**: the snapshot with the attempt's patch applied.

It then runs these checks:

1. **Scope.** Only the focus functions, private helpers they add, and
   `bfa_native/` may change. A module-level change, or an import hook without
   a port, is out of scope. This holds in every language.
2. **Build.** `[checks] build`, then `bfa_native/build.py` for ports.
3. **Native.** The generated glue and names are regenerated and must
   match. The kernel must be `kernel.s` for this machine's architecture and
   OS, and its `target.features` must cover what its instructions use (see
   above). Then every lab gate runs on the assembly of each kernel: assembly
   and ABI, assumption audit, guard-page harness, differential testing, edge
   cases and fuzzing, vector lanes and tails, held-out cases, and exhaustive
   proof when the domain is finite. The vector lanes and tails gate is
   systematic where random cases are not: every sequence length from 0 to
   33, then NaN, ±0.0, ±inf, the largest finite values and a subnormal (for
   ints: 0, -1 and the int64 limits) at each of the 19 positions of an
   otherwise ordinary sequence. A vector loop of up to 16 lanes, unrolled
   twice, then meets every tail length, and every position falls in a
   different lane, so a lane or a tail that mishandles a value cannot pass
   by chance. The same cases also run in the guard-page harness, so every
   tail length is checked against an over-read. The guard-page harness is the memory and calling-convention
   check: a separate process calls the kernel through an assembly
   trampoline that also checks, after every call, the callee-saved
   registers, the stack pointer and the floating-point control state.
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

   Inputs that take the original too long are left out, and the result says
   how many (`case_timeout_ms` for one input, `corpus_timeout` for each set).
6. **Workloads.** Exit status, stdout (minus `ignore_lines`), declared
   output files and state commands must match. A file the trial writes that
   the original does not is an error unless declared. Nondeterminism seen in
   the control makes the check *unclear* instead of failing.
7. **Timing.** Original, control and trial run in interleaved, shuffled
   rounds, and peak memory (VmHWM) is sampled. The speedup's 95% bootstrap CI
   must clear the bar `max(control noise, min_gain)`. A result that is too
   close to call is extended from `runs` to `max_runs` once.

   All that a busy machine can do to a run is to slow it down. BFA compares in
   two ways: each round by itself (a machine that is slow for minutes slows
   the whole round), and the fastest runs of each checkout (a machine that is
   slow for moments spares some). It uses the one in which original and
   control, the same code, differ less. A gain that only the fastest runs have
   does not count.
8. **Bugs in the program.** An edited function that BFA cannot call by itself
   (a method, a closure, often a function of the entry script) has no replay: it is
   judged by what the program prints and writes, and by the tests. To see
   whether those would tell, BFA plants bugs in that function and runs the
   original with them. If nothing notices, the attempt is inconclusive.

Step 8 runs your workload with wrong results on purpose, in a throwaway
checkout. If a wrong result could do harm outside of it (a request to a real
service, a shared database), give the workload disposable data, or set
`[proof] planted_bugs = 0`.

The verdict is `bfa_core::conclude`, a pure function. It applies these rules
in order:

1. **rejected**: any check failed, or a required check did not run;
2. **rejected**: the change is not measurably faster than the bar, a
   workload got slower, or peak memory grew more than `max_memory_growth`
   with 95% confidence (and by more than 2 MiB, about what loading a native
   library costs; 64 MiB in Java, C# and JavaScript, 8 MiB in Go, whose
   collectors take a larger heap when a program runs, and so allocates,
   faster);
3. **inconclusive**: the evidence is thin (an unclear check, an uncaught
   planted bug, or no passing correctness check);
4. **verified**: otherwise.

### Levels

The verdict also reports the level reached:

| Level | Earned by |
|---|---|
| V0 Builds | assembles and links; exported symbol checked; every argument fits the register-level ABI |
| V1 Differential | identical outcomes on random, captured and benchmark inputs |
| V2 Hardened | edge cases (boundaries, ±0.0, NaN, ±inf, empty, int64 limits), fuzzing, and vector lanes and tails (every sequence length 0–33, each special value at each of 19 positions) |
| V3 Memory-safe | guard-page harness on the assembled kernel: inputs flush against `PROT_NONE`, read-only inputs `mprotect`ed, and after every call the callee-saved registers, stack pointer and FP control state (MXCSR and x87 control word and the direction flag on x86-64, FPCR on AArch64) must be as they were |
| V4 Integrated | project tests and/or replay pass in the trial checkout |
| V5 Proven | equivalent on every input of a finite declared domain (exhaustive enumeration) |

For ports, the level is the lowest across the kernels, and a port below
`[native] min_level` is inconclusive. An attempt that edits a function without
a replay has no level, however good its other evidence. Contracts, provenance and the
assumption audit are described in [docs/CONTRACTS.md](docs/CONTRACTS.md).

## Configuration

```toml
[project]
name = "shop"
language = "python"                 # or a command speaking the adapter protocol
python = "python3"                  # runs Python workloads and BFA's adapters; a path (".venv/bin/python") is relative to this file
min_share = "1%"                    # functions below this share of the profile are not targets
needs = ["data"]                    # ignored by git, but the program needs it: every copy gets it

[[workload]]                        # one or more; each is timed and its output compared
name = "main"
run = ["python3", "workload.py"]
env = { CATALOG = "small" }         # also set while BFA profiles the workload and captures its calls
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
planted_bugs = 3                    # per function; 0: none are planted, in the function or in the program
fuzz = 64                           # generated replay cases per function
held_out = "20%"
case_timeout_ms = 2000              # the original's limit for one input
corpus_timeout = "5s"               # and for one set of inputs

[native]
enabled = true
cpu = "native"                      # extensions a kernel may use: native, baseline, x86-64-v2/v3/v4 (v3+ and native allow AVX2)
assembler = "clang"                 # assembler and linker driver (clang, gcc or cc); nothing is compiled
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
* the native-port strategy: kernels ship as the verified assembly, written
  straight from the Python function by BFA's own lowering (or by hand, or by
  a model) and searched by assembly-level edits, gated by CPU features at
  run time, with the assembly glue regenerated and compared at verify time;
* contract-typed edge and random cases in the replay;
* built-in edits that go by a function's structure, in nine languages and
  TypeScript, and a check that the program's output depends on the function
  they change;
* timings compared in the way that is steadiest on the machine at hand, so
  that a busy one hides no gain and shows none;
* survivor probing, so equivalent mutants do not count against a change;
* peak memory from VmHWM;
* V0–V5 levels next to the verdict;
* dicts and sets compared order-insensitively;
* per-kernel retry when a bundle fails.

## Limits

* Ports and replay need a language pack ([Languages](#languages)). For any
  other language, workloads are timed and their output compared, and
  `--profile-command` can rank functions.
* Native ports cover numeric and byte kernels: arrays of integers or floats
  (lists, slices, typed arrays, tables: whatever the language has), byte
  strings, and integer, float or boolean scalars. In Python these may also be
  in objects, tuples and lists of lists. Work on strings, dicts and sets,
  generators, recursion, and functions that return a list or an object they
  made stay as they are. So do methods of objects. In Python, though, a
  function that calls them can be ported with the methods built in.
* The assembly search is shallow. It covers loop alignment and the swaps of
  adjacent independent instructions in the innermost loop (x86-64 only), plus
  whatever a configured model writes. It is not a superoptimizer.
* Speed against a compiler: on the example kernels, compared with what
  clang -O2 made of the same exact semantics when BFA still went through C,
  `count_eligible_bids` runs about 16x faster and `close_pairs` about 2x
  faster (both vectorized), and the others run at the same speed. Those are
  serial chains that exact semantics fix: Python adds floats in order, so
  `dot` and `rms` cannot be reassociated into lanes, and a hash or Collatz
  step waits for the previous one. Measured with ctypes on a shared VM,
  where runs vary by up to 30%.
* The vector code is 2 lanes wide (SSE2, Advanced SIMD), or 4 (AVX2) where
  the lab measures AVX2 as clearly faster on a CPU and `[native] cpu` that
  allow it. AVX-512 and SVE are left to a model or a hand-written kernel,
  gated by `target.features`. AArch64 has no wider vectors than Advanced
  SIMD without SVE. Lists of ints are not vectorized (SSE2 has no 64-bit
  multiply or compare).
* The kernel ABI passes every argument in a register: at most 6
  integer or pointer registers on x86-64 and 8 on AArch64 (a sequence takes
  two, the result pointer one), and 8 float registers. A function that needs
  more is not portable. Python's kernels for objects get a block of memory
  instead.
* Assembly is checked by testing, not proven equivalent to the Python
  function. The gates are differential, edge, fuzz, held-out and guard-page
  testing, plus enumeration when the domain is finite. Guard pages catch
  reads and writes past the ends of the buffers, not every memory error
  inside them.
* The instruction scan knows the common extensions. Anything it does not
  know makes a kernel require every extension of the verifying CPU, which is
  safe but narrows where it runs; AVX-512 and SVE are not told apart by
  sub-extension.
* A port carries assembly for the architecture and OS it was verified on.
  Other platforms run the original code, and porting the same function there
  replaces the kernel: `bfa_native/` holds one platform per function. One
  port has no per-ISA variants
  yet, so a kernel that uses an extension (the AVX2 lowering, or one written
  by a model or by hand) runs only on CPUs that have it; other CPUs run the
  original Python, not the baseline kernel. `[native] cpu = "baseline"` (or
  `x86-64-v2`) keeps ports on every x86-64 CPU: the AVX2 lowering is then
  not tried, and no candidate may use AVX.
* The lowering and the glue emit x86-64 and AArch64, ELF and Mach-O, for
  Linux and macOS. CI runs all four on real machines (Linux x86-64, Linux
  AArch64, macOS on Apple Silicon, macOS on Intel). Other systems
  (Windows, the BSDs) are not supported.
* There are three built-in edits in a program's own language, one of them for
  Python, Ruby, PHP, Go, Java, C#, C++ and Rust, none for C, Lua and R. Beyond
  them, use a model, an agent or your own edit.
* JavaScript ports go into CommonJS modules. ES modules and TypeScript are
  profiled and edited, not ported.
* A kernel runs to its end. In Python and Ruby, the program's other threads wait
  for it, and so does Ctrl-C.
* A Python without the GIL (a free-threaded build) lays out its objects in
  another way. Kernels refuse to load there, and the program runs its own code.
* A port adds to the start of a program, because it checks its kernels before
  it uses them: 40 to 60 ms in Java and about 20 ms in C# (six and seven
  kernels, on a shared VM), a few ms in Python, Ruby, PHP, JavaScript and Lua,
  nothing measurable in R, and nothing in Go, C, C++ and Rust. The timings
  that decide about a port include it.
* In Rust, time spent in `const` and `async` functions and in functions that
  macros write counts for their callers. Programs built without Cargo are
  profiled and edited, but their functions are not replayed or ported.
* On a noisy machine a real but small gain can come out *inconclusive*.
  That is deliberate: raise `runs` or `max_runs`, or quiet the machine.

## Repository layout

```
crates/bfa-core     trusted core: values, contracts, generators, comparison, statistics, verdict, levels
crates/bfa-engine   sessions/store, scan, verify, go, port packaging, native lab, adapters, AI, MCP, reports, tune
crates/bfa-cli      the `bfa` binary and end-to-end tests
adapters/common     shared by every pack: the assembly writer, the lowering, the adapter host, glue helpers, planted bugs
adapters/python     Python adapter: profiling, capture, replay, planted bugs, recipes, lowering, glue, port runtime
adapters/<lang>     the other language packs (ruby, javascript, php, lua, r, go, java, csharp, c, cpp, rust; C and C++ share common/cfamily)
adapters/tests      every pack by itself: ports, edits and profiles of small projects
examples/           python-kernels (port), python-dedupe (same-language), c-tune (build flags), <lang>-kernels
docs/               PLAN.md, ADAPTER_PROTOCOL.md, CONTRACTS.md, LANGUAGES.md, COMPARISON.md
tools/              compare_fast_anything.py: runs BFA and fast-anything on the same programs (COMPARISON.md)
.claude-plugin/     Claude Code plugin manifest and marketplace
skills/             the plugin's skills: profile, optimize, port, verify
.mcp.json           starts `bfa mcp` for the plugin (and for Claude Code opened in this repo)
```

## Testing

```sh
cargo test --release --workspace                 # unit tests + end-to-end (needs python3 and clang or cc, used as assembler)
python3 adapters/python/tests/test_lowering.py   # differential tests of the lowering and the glue
python3 adapters/python/tests/test_shapes.py     # Python's kernels for objects, tuples, nested lists and arrays
python3 adapters/python/tests/test_tables.py     # every operator and use of a sequence, with edge values of every kind
python3 adapters/tests/test_packs.py             # every language pack (or name some: ... test_packs.py lua go)
python3 adapters/tests/test_profiles.py          # where a small program's time goes, in every language
python3 adapters/tests/test_recipes.py           # the built-in edits, in every language that has them
```

A language whose tools are not installed is skipped; with
`BFA_REQUIRE_TOOLS=1`, as in CI, its tests fail instead.

`test_recipes.py` runs a program for each language, as it is and with every
edit made. Its functions are named `ok…` (an edit must be offered) or `no…`
(none may be), and they print what they return for the values that sets and
lists compare differently. The output must be the same.

`test_lowering.py` lowers every function in `adapters/python/tests/samples.py`
to assembly, then compares the kernel (through ctypes) and the glue (through
a real import) with Python on random inputs. A kernel may decline an input,
but when it answers it must agree exactly. Every function also gets the lane
cases: every sequence length 0–33, and special values at every position of
a 19-element sequence. On x86-64 it also writes the AVX2 lowering of every
function with a vector loop, assembles it for Linux and macOS, and runs it
on the same cases when the CPU has AVX2. Where `qemu-aarch64`, `ld.lld`
and the AArch64 C runtime are installed, it also runs the AArch64 kernels
through a freestanding assembly runner. It also checks the glue's guards:
changed constants, replaced builtins and functions of `math`, domains,
aliasing and reference counts.

`test_shapes.py` does the same for the functions in `shaped.py`, which take
objects, tuples and nested lists. A kernel is made for the kinds of things
that the recorded calls passed, so the tests also put something else into
every place of the arguments (`None`, another number, a subclass, a longer
tuple), and change the helpers, methods, constants and classes that a kernel
has built in. `kinds.py` and `sized.py` have small functions that turn on what
kind of thing something is, and on how much memory a number asks for.

`test_tables.py` writes some 4,600 small functions, one for each operator,
built-in function and use of a sequence with each kind of operand. It makes
kernels of those that have one (about 2,900), and compares them with Python on
half a million combinations of edge values: the same result, the same
exception, the same arguments afterwards.

CI (`.github/workflows/ci.yml`) runs all of this on Linux x86-64, Linux
AArch64, macOS on Apple Silicon and macOS on Intel, in three jobs a machine:

* `engine`: the unit tests, Python end to end, `test_lowering.py` with 500
  cases a function, `test_packs.py`, `test_profiles.py` and `test_recipes.py`;
* `languages`: every other language end to end, and the three tests of the
  packs again;
* `examples`: every language's example is ported on that machine and built;
  the job checks that its kernels run and that the workload's output is
  identical, and times it.

The three jobs use different versions of the languages: `engine` the newest,
`languages` the oldest supported, `examples` common ones. Python's object
layouts differ between versions, so all three run `test_shapes.py` and
`test_tables.py`.

On each machine the lab measures its own kernels: on the Intel Mac, which
has AVX2, the AVX2 lowering wins; on Apple Silicon, the Advanced SIMD one.
On macOS the Python tests also read the CPU through the glue's `sysctl()`
and compare it with the `sysctl` command.

The end-to-end tests run the binary on private copies of the examples, each
with its own `BFA_HOME`:

* a port is verified, then applied, and the workload's output is unchanged
  with the kernel running natively. The search tried assembly edits (and,
  on an AVX2 CPU, the AVX2 lowering), the evidence includes the vector
  lanes and tails gate, the patch ships `kernel.s` and no C kernel, and the
  manifest names this machine's architecture and, for an AVX2 kernel,
  `avx avx2`. The patch contains no C (`glue.s`, no `glue.c` or
  header). The runtime refuses a kernel whose extensions the CPU lacks or
  that was built for another architecture. `undo` restores the project byte
  for byte;
* the built-in edit of a Python function is verified, as are those of a
  JavaScript module and of a C++ program with its own build command. One of
  a function that the program's output does not depend on is not. A program
  that needs its installed packages and ignored data finds both in every
  copy;
* where a command takes longer to start its program than the program runs,
  the estimate of what an edit can gain says so;
* a mock agent's first edit (`dict.fromkeys`, which breaks unhashable items)
  is rejected, and its second edit, made after the feedback, is verified;
* a hand-written x86-64 kernel (AVX instructions, and a loop that reads
  one element past the end) is rejected while the manifest claims only the
  baseline, with `avx` named as missing; once `avx` is declared, the
  guard-page harness rejects the over-read (SIGSEGV), a kernel that counts
  in `rbx` without saving it is rejected for not preserving `rbx`, and the
  rejected attempt cannot be applied;
* the MCP server lists its tools (none takes a project path or an agent),
  answers calls, sends increasing progress notifications on a long call,
  honours `compact`, and prints a client configuration;
* the plugin manifest, marketplace and `.mcp.json` agree, and every tool a
  skill names exists;
* in every other language (`crates/bfa-cli/tests/lang_*.rs`) the example's
  port is verified at V4, applied and built; the workload's output is
  unchanged with the kernels running, and with `BFA_DISABLE=1`, which stops
  them; an edited function runs its own code; `undo` restores the project.
