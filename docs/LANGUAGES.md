# Language packs

BFA's engine knows nothing about any one language. A language is a
directory, `adapters/<name>/`, with a `language.json`. `build.rs` embeds every
file under `adapters/` but the tests, so `bfa` stays self-contained, and adding
a language changes no Rust. This page explains how to write one. The Ruby
pack (`adapters/ruby/`) is the reference: every section below points at the
file in it that does the job.

```text
adapters/
  common/                    shared by every pack (Python)
    bfa_asm.py               the assembly writer: x86-64 and AArch64, ELF and Mach-O
    bfa_lower.py             annotated Python -> kernel assembly (exact semantics)
    bfa_host.py              HostAdapter: the protocol, a runner process, timeouts
    bfa_glue_common.py       glue helpers: scalar guards, length groups, aliasing
    bfa_mutate.py            planted bugs (token-level mutants, per syntax family)
    bfa_text.py, bfa_tree.py read a file: tokens, statements, definitions (no types), for every language with braces and Ruby
    bfa_recipes.py           built-in edits in the program's own language, by structure
    bfa_edits.py             the adapter methods for edits, on top of these three
  ruby/
    language.json            what the engine needs to know
    bfa_adapter.py           the adapter: a HostAdapter subclass
    bfa_ruby_front.py        front-end: a method -> annotated Python + contract types
    bfa_ruby_glue.py         boundary glue: a Ruby C extension, written in assembly
    runner.rb                runs Ruby code for the adapter (JSON lines)
    port/bfa_native.rb       port runtime, shipped in bfa_native/
    port/build.rb            port build: assembles kernel.s + glue.s, links
  tests/
    test_packs.py            every pack by itself: ports, edits, ports again
    pack_cases.py            the small project it does that with, per language
    test_profiles.py         where a small program's time goes: scripts, methods, closures, generics
    test_recipes.py          the built-in edits, on the programs in recipes/
examples/ruby-kernels/       an example project with bfa.toml, workload, tests
crates/bfa-cli/tests/lang_ruby.rs   the end-to-end test of the pack
```

The other packs follow the same layout: `javascript` (Node.js), `php`, `lua`
(5.4), `r`, `go`, `java`, `csharp`, `rust`, and `c` and `cpp` (sharing
`common/cfamily/`). `python` has more files, because it also lowers functions
that take objects and nested lists ([below](#more-than-numbers-python)). Each adapter's docstring says how it runs code, what its
front-end accepts, and how its port reaches the kernel; the README's Languages
table sums them up.

## Working on a pack

Set `BFA_ADAPTERS_DIR` to an `adapters/` directory and `bfa` reads the packs
there instead of the copy built into it, so a pack can be developed with one
prebuilt `bfa` and no Rust build:

```sh
export BFA_ADAPTERS_DIR=$PWD/adapters
bfa languages                       # the pack is listed
bfa -C examples/lua-kernels scan    # discover, inspect, lower, profile
bfa -C examples/lua-kernels go --port --focus kernels.dot
bfa -C examples/lua-kernels context --attempt <id>   # every gate, with its evidence
```

The adapter's stderr (and the runner's, and whatever user code prints) goes
to `bfa`'s stderr. A session keeps its state under `BFA_HOME` (default
`~/.bfa`); pointing it at a scratch directory gives a clean slate.

## language.json

| Field | Meaning |
|---|---|
| `name` | `[project] language` in bfa.toml, and the directory name |
| `display`, `fence` | "Lua"; the Markdown code-fence tag for prompts |
| `exts` | source extensions; the scope gate uses them to recognise source files |
| `edit_exts` | more extensions whose functions can be profiled and edited, but not ported (`.ts`, `.h`) |
| `script` | the adapter program, relative to the pack (run with `python3`) |
| `runtime` | command printing the runtime's version (`bfa doctor`) |
| `port_build` | run in the project root after a port is written: builds `bfa_native/` (empty if the project's own build does it) |
| `workloads`, `run` | `bfa init`: files that look like workloads, and how to run one (`{}` is the file) |
| `tests`, `markers` | `bfa init`: the usual test command; files that mark a project in this language |
| `about` | `bfa languages`: one line per topic |
| `comment` | line comment prefix for generated lines (`#`, `//`, `--`) |
| `memory_slack_kb` | how much a change may add to the peak memory before it counts as growth (default 2048): more where a garbage collector decides the size of the heap |

## The adapter

The adapter is a Python program speaking the adapter protocol
(`docs/ADAPTER_PROTOCOL.md`) on stdin/stdout. `bfa_host.HostAdapter`
implements the protocol; a pack subclasses it (`ruby/bfa_adapter.py`) and
provides:

* `NAME`, `DISPLAY`, `CAPABILITIES`;
* `runner_argv()`: the command that starts the runner;
* `functions()`: `[{function, file, line}]` for every function the
  front-end can see. Function ids are the language's own way of naming a
  function (`Kernels.dot`, `pkg.Dot`, `Kernels::dot`) and are what
  `--focus` takes;
* `analyze(function)`: the contract (see below);
* `make_glue(contract, ext_name, target)`: the glue's assembly text;
* `port_files()` and, with the `port_hook` capability, `port_hook()`, built on
  `bfa_host.put_hook(text, block, place)`, which replaces the block of an
  earlier port;
* optionally `glue_flags()` (link flags for kernel + glue) and `plant()`.

Capabilities decide what the engine does:

| Capability | Unlocks |
|---|---|
| `discover` `inspect` `lower` `glue` `execute` `bench` | the lab: differential tests, edge cases, lanes, guard-page harness, timing |
| `domain_guards` | the glue enforces `[kernel.domain]` and equal-length groups |
| `port`, `port_hook` | `go --port`: a port patch; the adapter places its own hook |
| `static_kernel` | for a port assembled into the project's own program (Rust): its kernels do not export their symbols |
| `profile` | `scan` ranks functions by time in the workload (without it, `--focus` names them) |
| `capture`, `replay` | the workload's real arguments are captured and replayed against the trial |
| `plant` | planted-bug gate: mutants of the function must be caught by the evidence |
| `scope` | the adapter can tell which functions a diff changes: edits in the language itself are allowed |
| `edits` | built-in recipes, and bugs planted in the program for functions that cannot be replayed |

A pack without `scope` may change a source file only by `bfa:native`
blocks: the engine compares the file with every block (and the one blank
line before each) removed against the original. Put exactly one blank line
before each block you insert and nothing else, and the check holds.

## The runner

Code in the project's language runs in a runner the adapter starts:
`runner.rb` for Ruby. It reads JSON-line requests from the file descriptor
pair in `BFA_RUNNER_FDS`, so user code that prints cannot corrupt the
protocol. The methods and the value encoding (floats as IEEE bit patterns,
big integers as decimal strings) are documented at the top of
`common/bfa_host.py`. The adapter enforces every timeout by killing the
runner and starting another, then replaying the corpora it remembers, so a
runner never has to interrupt user code and a crashing kernel costs one
case.

For `execute` and `bench`, `impl` is the reference (the user's function)
or a native library (`lib`, `ext`): the kernel and the glue linked into one
shared library, which the runner loads the way the project's runtime loads
native code and calls through the glue. Native calls must go through the
glue, never straight to the kernel: the glue is what is verified.

For a compiled language the runner is a harness program: generated, built
against the project's code (a `main` package for Go, a class for Java, a
crate for Rust), started once per session and rebuilt when sources change.
The harness may be written in the host language (it is test scaffolding,
not shipped code), or for C, in Python calling a shared library with ctypes.

`capture` sees every call of a hot function, and a hot function can take
large arrays thousands of times. Encode only the calls that take a
reservoir slot, and count distinct calls by a hash (or, where hashing every
element is too slow, a sketch), never by keeping each call's encoding: the
Lua and JavaScript packs first did that and needed minutes and gigabytes
for a workload that ran in a second.

## The profile

`profile` answers one question: in which of the project's functions does the
program spend its time? It decides what BFA works on, so a function that it
leaves out is never made faster. These rules came out of comparing BFA with
other tools on their own example programs, most of which are one script with
everything in it:

* **Every function of the project counts**, not only those a port can go
  into: the script the program starts with, methods, closures, generic
  functions, a crate's `main.rs`. Mark those that a port cannot replace
  `portable: false`. They can still be edited in their own language.
* **A function without a name counts for the one around it.** The time of a
  callback, a block or a lambda belongs to the function whose text has it.
* **What a built-in function does counts for its caller.** A program can have
  all its time in `sort`, `find` or `join`, and only the function that calls
  them can do something about it. Weigh samples by time, not by instructions.
* **Run the program as it is**: the workload's own command and environment,
  and the build that `[checks] build` names. A script knows whether it was
  started as a program (`if (sys.nframe() == 0)` in R, `$0 == __FILE__` in
  Ruby, `DATA`, its arguments), and one that is loaded by a runner can do
  nothing at all. Most languages load a file before the program when an
  environment variable names it: put the profiler and the recorder of calls
  there. `bfa_host.run_probed` starts the command that way and collects what
  each of its processes wrote; `bfa_host.merge_captured` makes one result of
  their calls. Load no library there that the program may want in another
  version.
* **A program can end anywhere**: with `exit`, `os.Exit` or
  `Environment.Exit` in the middle of a function. Write the profile and the
  captured calls then too, and count the calls that are not over.
* **Prefer sampling.** A profiler that stops at every call makes small
  functions look expensive. If yours does, leave out what it takes itself.

| Pack | Measures with | Kind |
|---|---|---|
| python | `cProfile`, in the adapter's process | every call |
| ruby | `TracePoint`, in every Ruby process the command starts, through `RUBYOPT` | every call |
| lua | a hook every so many VM instructions, in every Lua process the command starts, through `LUA_INIT_5_4` | samples |
| r | `Rprof`, in every R process the command starts, through `R_PROFILE_USER` | samples |
| javascript | Node's own profiler (`--cpu-prof`), in every process the command starts, in two runs; reads source maps | samples |
| php | a timer in each function, added while PHP loads the file | every call |
| go | `runtime/pprof`, added to package `main` with `go build -overlay` | samples |
| java | JDK Flight Recorder, through `JAVA_TOOL_OPTIONS` | samples |
| csharp | a timer in each method, in the program compiled in memory; where small methods are called often, a second run without theirs | every call, small methods some |
| c, cpp | a timer in each function, in a copy that the project's own build builds; a second run as for C# | every call, small functions some |
| rust | the same, in every crate of the package or workspace | every call, small functions some |

Noting down a call takes longer than many a function does. In a program that
calls some tiny function often, a loop with half of the time can seem to have
a twentieth of it. So the packs that stop at every call measure what that
takes, on empty calls, and leave it out of the times and of the program's run
time. Lua's does the same with the count of instructions that its samples
need. A machine's speed can change between that measurement and the program,
so rather take off too little: a function that seems slower than it is does
less harm than one that is missing. `test_profiles.py` has programs that know
how long their parts take.

In C#, C, C++ and Rust that is not enough. Their compilers put small
functions into the callers, and a timer in a function keeps them from it: the
program can take several times as long, and most of that is not the timer's
own work. These packs time only one call in about 32 of a function that takes
less than 200 ns. When the timers of such functions still take more than a
tenth of the time, the program runs again without them. That run says how
long each function takes together with the small ones that it calls, and the
first run how they share that time (`common/bfa_profile.py`).

A sampling profiler sees what the compiler left of a program. V8 counts the
samples of a function that it inlined for the caller, and those of a built-in
method like `includes` for the caller of the function that calls it. So the
function that takes all the time can be missing from the profile, which then
shows its caller, a library or Node.js itself. The JavaScript pack runs the
program twice: as it is, for how much time each line takes, and with inlining
switched off, for whose lines they are. If your profiler has the same flaws,
test with a small function that is called in a hot loop, and call that loop
from different places (`INLINED` in `test_profiles.py` has such programs).

## Edits in the language itself

Not every slow function needs assembly: many need a set instead of a list.
The capability `edits` gives a pack the built-in recipes (`common/bfa_recipes.py`),
planted bugs for functions that cannot be replayed, and the scope check for
edits by a model or by hand. A pack inherits it from `bfa_edits.Edits` and says
which files are sources, how to read one as text, and which id a function has.

The recipes know structure, not names. `bfa_text.py` reads a file into tokens
and definitions, `bfa_tree.py` a function into statements, and a `Dialect` in
`bfa_recipes.py` says how the language spells a search, an append, a set, and
where its sets compare differently from its `==`. A recipe must understand every
mention of a list between its creation and its last search, or it offers
nothing. To support a language, write its `Dialect`, and a program in
`adapters/tests/recipes/` with functions named `ok…` (an edit must be offered)
and `no…` (none may be). The test runs that program as it is and with every
edit made, on the values that sets and lists compare differently (NaN, -0, 1
and "1", 1 and 1.0, null), and the output must be the same.

## The front-end

The shared lowering reads a restricted, annotated Python function and
writes assembly with that function's exact semantics, or declines. A
front-end translates one function of its language into that Python,
spelling out each semantic difference with a pseudo-builtin (the list is in
the docstring of `common/bfa_lower.py`): Lua's `//` on integers is floor
division, as Python's, but Go's `/` truncates (`_bfa_tdiv`), Java's `int`
wraps (`_bfa_wrap32`), C's `%` keeps the dividend's sign (`_bfa_tmod`), a Lua
index is 1-based and must be in range (`xs[_bfa_ix(i - 1)]`), and only `nil`
and `false` are false in Ruby and Lua (`_bfa_truthy`). A plain `xs[i]` has
Python's meaning (negative indices count from the end): use it only where
the source means the same, such as a counter of `range(0, len(xs))`, which
also lets the lowering vectorize the loop.

The contract (`docs/CONTRACTS.md`) has the parameter and result types
(`bigint`, `i64`, `i32`, `f64`, `bool`, `slice<T>`, `mut_slice<T>` with
`T` in `bigint i64 i32 f64 u8`), facts about the language
(`provenance: "language"`: what the kernel must reproduce) and inferred
facts (`provenance: "inferred"`: what the analysis found, with `guarded`
for what the glue re-checks on every call). `contract.adapter` holds what
the pack needs later: `file` (relative to the project's root), `module` and
`qualname`, which the engine reads too, and `py`, `consts` and `line_map`
(generated line -> source line, so a decline names the right line).
`called_with` (optional) is the signature to show for the function when its
kernel has other parameters.

A front-end declines with a reason rather than guess: a function it cannot
translate exactly is reported by `scan` as not lowerable, with the reason.
Types come from the language where it has them, and from annotations where
it does not (RBS or YARD for Ruby, LuaLS or JSDoc comments, R's
`stopifnot(is.double(x))` style). Parsing should use the language's own
parser where one is available to programs (Ripper for Ruby, `go/ast`,
`javac`'s tree API, `syn` via a harness, R's `parse()`), through the runner.

### More than numbers (Python)

The shared lowering takes numbers and flat arrays of them, and calls nothing
but a few built-in functions. Number-heavy Python is seldom written that way:
it has a matrix class with `__getitem__`, bodies as tuples of lists, an inner
loop in a function of its own. So the Python pack has a second lowering, which
it uses where the first one declines:

| File | Its part |
|---|---|
| `bfa_capture.py` | notes the *shape* of the arguments in the workload's calls: `Array2D(data: array('d'), height: int, width: int)` |
| `bfa_shapes.py` | turns a shape into a *layout*: which numbers the kernel needs, and as which flat parameters. Takes arguments apart and builds them, both ways, for tests |
| `bfa_struct.py` | runs the function in the abstract, with that shape. Calls of the project's functions, methods, properties and operators are worked out in place, and what is known beforehand (`isinstance`, a default, a class attribute) leaves no code. Loops over numbers remain, with the same exact arithmetic |
| `bfa_layout_glue.py` | the glue: takes the arguments of a call apart, runs the kernel, and puts back only what changed |
| `port/_links.py` | checks, in the running program, that all the kernel has built in is still what it was |
| `bfa_small.py`, `bfa_calls.py` | small calls made of the captured ones, to vary for tests, and the way from the engine's flat values to real arguments |

Such a kernel makes calls disappear, and that is most of its gain. So one for
the outermost function is worth more than one for each function below it, and
the engine picks that one (`choose.rs`), if the profile says who calls whom
(`from` in the answer of `profile`).

It has no vector code yet. A function that both lowerings can take goes the
first way.

## The glue

Glue is the boundary between the host runtime and the kernel. It is
assembly, written with `bfa_asm` (helpers in `bfa_glue_common.py`), for
x86-64 and AArch64, Linux and macOS, like the kernel. It must keep the
obligations in `docs/ADAPTER_PROTOCOL.md`:

1. take only argument representations it converts exactly, and run the
   original for anything else;
2. enforce the developer domain and equal-length groups (`domain_guards`);
3. re-check guarded facts on every call: constants, and that whatever the
   kernel relies on by its name is still the language's own (`abs` and
   `math.sqrt` in Python, `Integer#times` in Ruby, `Math.sqrt` in JavaScript,
   `ipairs` in Lua, `sqrt` in R). Comparing the kernel with the original shows
   nothing of a check that is missing, so `REPLACED` in `pack_cases.py` has a
   case for it;
4. on `BFA_FALLBACK`, run the original with untouched arguments: a kernel
   may have written part of a mutable argument before it falls back, so
   mutable arguments are copied in and written back only on `BFA_OK`;
5. count calls and fallbacks.

When it depends on the layout of the runtime's objects (Ruby's `RArray`
flags), the glue checks that layout once, when it loads, against the
runtime's own functions, and stays out of the way (the original runs) if
anything differs. Compiled languages need much less glue: their arguments
already have one representation, so it checks lengths, aliasing and the
domain, then calls the kernel.

## The port

`go --port` writes a patch with `bfa_native/` (the runtime files from
`port_files()`, then `kernels.json` and `kernels/<symbol>/{kernel.s,
glue.s, contract.json, function.txt}`) and a hook in each ported source file,
from `port_hook()`. After `bfa apply`, the developer runs `port_build`; the
engine runs it too before tests and the workload. What a runtime must do:

* load nothing, and change nothing, when the build is missing or older than
  the assembly next to it, the CPU lacks the kernel's target features
  (`/proc/cpuinfo` flags on Linux, `sysctl` on macOS: see
  `ruby/port/bfa_native.rb`), or `BFA_DISABLE=1` is set;
* use a kernel only for the function it was verified for (next section);
* take the kernels of a file from its own project's `bfa_native/`, and share
  nothing with other ports (the section after it);
* bind the original for fallback, then route calls through the glue;
* report state, calls and fallbacks per kernel (`BfaNative.status`);
* never break the program: whatever goes wrong in a hook or the runtime, the
  original runs;
* add little to the program's start. Its own work takes no time; what it
  loads for it does. Hashing with the platform's library took 40 ms in Java
  and 5 ms in Node, reading `kernels.json` with .NET's JSON package 18 ms, and
  R spent 60 ms on compiling functions that run once. Compare files instead of
  hashes, let the build write what the runtime needs in the language's own
  form, and keep tables for one platform out of the others' way.

Interpreted languages replace the function at load time (Ruby aliases the
method and binds a native one; Lua replaces the table field). Languages
whose functions cannot be replaced from outside put a block at the top of
each ported function that tries the kernel first and falls through to the
original body, plus at most one block where declarations go (imports, an
`extern` block). The build may generate code into `bfa_native/_build/`, but
the source must still build and run correctly when `_build/` does not exist.

### A kernel stands for one text of its function

People edit ported functions. The next run must do what the new code says,
without any BFA command: a kernel is used only while the function *that is
really running* is the one it was verified for, and so are the constants,
macros and types the kernel has built in. Compare what runs, not what a file
says, wherever the language allows it:

| Pack | Compares |
|---|---|
| python | the function's code object with the one `function.txt` compiles to; the same for every function and method that the kernel has built in |
| ruby, php, lua | the lines of the running definition in its source file |
| javascript | `Function.prototype.toString()` of the export |
| r | the function's parse tree |
| go | the source file the program embeds (`go:embed`), at start-up |
| rust | the source file (`include_str!`), in a constant the compiler evaluates |
| java, csharp | hashes of the method's bytecode or IL, constants included, with those in `code.txt` |
| c, cpp | the source file's time (`__TIMESTAMP__`) with the one `build.py` saw; `build.py` compares the text |

A kernel that has other functions built in stands for their text too, for the
classes whose methods they are, and for the names they were reached by. Here a
program can change any of it while it runs (a method replaced in a test, a
subclass, a global set to another function), so Python's glue compares all of
it on every call.

Constants that the text only names are guarded by value: by the glue on every
call (Python, Ruby, PHP, Lua, R), by the hook, which compares them or hands
them over (JavaScript, Go, Rust), or by checks of macros and types in it (C and
C++). Where neither works (C and C++ `enum`, `constexpr` and `const`
globals; a C# `static readonly` field), the front-end declines the function.

Traps the packs fell into, all covered by `adapters/tests`: a line added above
the function (line numbers move, the text does not), a form feed or a byte
outside ASCII before it, a constant that is gone rather than changed, a
library built before the last port, a second function whose name starts with
the first one's, and code that can be replaced while the program runs (the
Java and C# runtimes use no kernel under a debugger).

### A program may use several ported projects

Two libraries in one program can both be ported, each by itself, and have
files and functions of the same names; in Rust they can be two versions of one
library. A kernel of the wrong one gives wrong results. So:

* The hook finds `bfa_native/` from the place of the hooked file, never from
  a search path (`import bfa_native` gives any project's) or the working
  directory. State that a runtime keeps is kept for each folder.
* A library that is loaded resolves its glue's call to its own kernel:
  `-Wl,-Bsymbolic` on Linux, where a loader may have made another library's
  symbols global.
* Where the assembly goes into the program itself (C, C++, Rust), symbols are
  weak or guarded by `.ifndef`, because link-time optimization can merge
  copies, and their names contain a hash: of the assembly (C and C++, in
  `build.py`), or of all that the function means (Rust, in `symbol_for`).

One library can also be there twice: a file loaded again, or reached by two
paths. Every copy has its own constants and its own original function, but a
library that is loaded has its data once. So either the native function
carries what belongs to its copy (Lua, R, JavaScript), or only one copy uses
the kernel (Python the first, Ruby the last).

### A ported function stays the same function

Programs pass functions around, not only call them. What takes the place of
the original keeps what the language lets a program see: name, arity,
signature, documentation, text, attached properties. Test it as a value too:
handed to a higher-order function, curried, compared, and, where the language
can, sent to another process or saved to a file. (R's wrappers first held an
address, which is nil after serialization, so ported functions failed in
worker processes and in installed packages; Ruby's methods took any number of
arguments, so `curry` failed.) `VALUES` in `adapters/tests/pack_cases.py` has a
program for each language where the hook replaces the function; where the hook
is inside it (PHP, Go, Java, C#, C, C++, Rust), there is nothing to keep.

### Load native code only from where the project is

A runtime that searches for `bfa_native/`, or remembers where it was, may find
one that somebody else made. Search upwards from the hooked file, never from
the working directory, and refuse a folder in which every user may create
files (world-writable, like `/tmp`), at the folder found and, for a remembered
path, at every folder above it.

### Porting again

Porting again must work on a ported project, and change nothing when nothing
changed. The engine runs the project's own code for every reference (it starts
adapters with `BFA_DISABLE=1` for that), so an adapter must read a function
as if its hook were not there: `bfa_host.strip_hooks` removes the blocks, and
`bfa_host.blank_hooks` keeps lines and columns for a parser.

## macOS

The macOS runners caught what Linux could not:

* The temporary directory `/var/...` is a symlink to `/private/var/...`.
  Tools that resolve their working directory (go, cargo, javac, clang)
  report paths that no longer match ones built from the unresolved root:
  resolve the project root with `os.path.realpath` in `initialize` (see
  `go/bfa_adapter.py`), and test once with the project and `BFA_HOME` under
  a symlinked directory.
* Apple's linker needs libSystem for any shared library: link the port as
  the lab does, `cc -shared <ldflags> ... -o out -lm`, never with
  `-nostdlib` alone (extensions loaded by an interpreter add
  `-undefined dynamic_lookup`).
* Homebrew moves faster than Linux distributions (its `lua` is 5.5, its PHP
  is newer than Ubuntu's): check the runtime's version and decline clearly,
  and pin the version a pack targets in CI.
* Apple clang vectorizes loops that GCC at -O2 leaves scalar, so C and C++
  examples show their gain with Homebrew GCC there.

CI also runs newer versions than the ones a pack was written with. The C#
pack stopped working with the .NET 11 SDK, because an enum of the compiler's
has two names for one value and `ToString()` had begun to give the other one:
send names a pack chose, not ones a runtime prints.

## Tests and examples

Each pack ships `examples/<name>-kernels/` (a bfa.toml, a workload printing
a checksum, a test command, a few kernels: a float count, a dot product, an
integer hash, an in-place scale, a nested-loop pair count) and
`crates/bfa-cli/tests/lang_<name>.rs`, which copies the example, runs
`scan` and `go --port --focus <fn>` (verified, V4), checks the patch, applies
it, runs the workload (same output) and tests, shows that the native kernel
ran and that a fallback leads to the original, and undoes it exactly. CI
installs the runtime and runs the same flow on Linux and macOS.

`adapters/tests/test_packs.py` tests a pack without the engine: it ports the
small project of `pack_cases.py`, then compares its output with an unported
copy's after the port, after each edit of a function or constant (before and
after the port's build step), with the edits undone, and ported again. Then
one program uses two ported libraries with the same names in them, and one
replaces every builtin and library function that a kernel relies on, and puts
it back. Add a case for every bug: a project in a few files, the functions that
must run their kernels, the ones that must be declined and why.

```sh
python3 adapters/tests/test_packs.py lua           # seconds, no Rust build
python3 adapters/tests/test_packs.py --keep lua    # leaves the project for a look
```

Python's second lowering has a test of its own,
`adapters/python/tests/test_shapes.py`. It runs the kernels of the functions
in `shaped.py` through their glue and compares them with Python: on the calls
they were made for, on small ones and on variations of both; after every
change to something that a kernel takes for granted; and with arguments of
other kinds, with aliases, with exceptions, and with calls within calls. Add a
function there for everything the lowering learns, and a line to the tables in
`test_tables.py` for every operator, built-in function or method.

A kernel must not decide anything by the kind of a thing that its glue does not
look at. In `bfa_struct.py` two methods see to that: `got` for a part of the
arguments that the code only passes on, `kind_of` where something depends on
what it is. The small functions in `kinds.py` turn on such decisions. Those in
`sized.py` make something as long as a number says, and the contract has to name
that number (`sizes` in [CONTRACTS.md](CONTRACTS.md)).

A pack is done when `go --port` verifies the example at V4 with every gate
the pack's capabilities allow passing, the applied port is faster on the
workload, it works on x86-64 Linux and macOS (Apple silicon: AArch64), and
`cargo test` passes.
