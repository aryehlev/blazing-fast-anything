# BFA — refined plan

This revises the original BlazinglyFastAnything design. The architecture is
kept (adapters → profiler/behavior extraction → optimization engine → native
codegen → verifier + benchmark engine → output). What changes is the
*order* in which it is built and the *spine* it is built around: the trust
boundary and the evidence each result carries. Phases 1 to 1h of this plan
are implemented in this repository.

## 1. What changed, and why

| Original plan | Refined plan | Why |
|---|---|---|
| Verification is a stage after generation | Verification is the spine: a small trusted core judges evidence produced by untrusted parts | With AI in the loop, generation is cheap and unreliable; the product is the judgement. Keeping the judge small (no I/O, deterministic) is what makes its verdicts trustworthy. |
| Native code must match the original everywhere | **Guarded native with fallback**: a kernel covers a verified envelope; generated boundary glue routes everything else to the original | Exact equivalence for all inputs is impossible for most dynamic-language code (bignums, exceptions, subclasses). Equivalent-on-envelope + exact fallback is achievable, testable and fast. It also makes developer preconditions *safe*: the glue enforces them. |
| Modes A, B, C side by side | **B first, then A, then C-lite, then C** | Mode B (hot functions) captures most of the Amdahl value at the lowest risk. Mode C (transpile) has the largest semantic surface (GC, exceptions, reflection) and the weakest verification story; it comes last and must fail loudly rather than drop semantics. |
| Behavior extraction | **Contract-first**, every fact with provenance (`language` / `inferred` / `developer`), candidates must declare what they rely on | Prevents "AI invents a convenient precondition". Inferred facts are usable only if runtime-guarded or explicitly approved. |
| Benchmark the function | **Benchmark through the real boundary** | Measured on CPython 3.13: a Python loop costs ~42 ns/element, but a ctypes shim (array('q') conversion ~22 ns + type scan ~15 ns per element) would erase most of a native speedup. Hence generated extension-module glue, and speedups measured *including* conversion. |
| Evaluate every candidate fully | **Cheap-first evaluation economy** | Most candidates die in milliseconds (build, assumption audit, guard-page harness, differential). Test suites, replay, proofs and long benchmarks are spent only on finalists. |
| Differential testing | **Plus held-out re-verification** | The search (and the AI) adapt to the corpus they see. Finalists are re-verified on a fresh seed nothing in the search has seen, so a candidate cannot overfit the tests. |
| Beam search, evolutionary, superoptimizer from the start | **Beam search over the directly generated assembly, constrained assembly mutations and AI-written assembly first; a full superoptimizer later** | The plan's "start with AI-generated assembly and constrained instruction mutations" is the first step. Superoptimizers (STOKE/Souper-class) are expensive and narrow; they pay off on small leaf kernels once the loop around them works. |
| Native assembly is the output | **Assembly is the artifact at every stage**: written directly (no C, no compiler), searched, verified and shipped as `kernel.s`, with the target ISA recorded and checked at run time | If C were shipped and rebuilt on the user's machine, the instructions that ran would not be the ones that were verified; if C were an intermediate step, a compiler would choose the instructions instead of BFA. A kernel that uses an extension the CPU lacks must never load. |
| Results | **Content-addressed and reproducible** | Candidate id = hash(contract, toolchain + CPU fingerprint, assembly). Seeds are recorded. A kernel tuned for one CPU is never silently reused on another. |
| Speedup numbers | **Claims with error bars** | Interleaved randomized-order runs, compared by rounds or by the fastest runs (whichever agrees better on identical code), bootstrap CI, noise floor, real captured inputs, fallback rate reported. A winner's CI lower bound must clear `min_improvement` and noise. |

## 2. Trust boundary

```
            untrusted producers                         trusted core (bfa-core)
  ┌────────────────────────────────────┐      ┌───────────────────────────────────┐
  │ language adapters (own process)    │      │ types & ABI v1                    │
  │ exact lowering · hand-written · AI │ ───▶ │ contracts + assumption audit      │
  │ assembly writers, assembler, linker│ evid.│ input generators (seeded)         │
  │ search strategy                    │      │ outcome comparison                │
  │ guard harness, test suites         │      │ statistics · level ladder · Amdahl│
  └────────────────────────────────────┘      └───────────────────────────────────┘
```

Crash containment: candidate code runs first in a separate guard-page
harness process, then inside the adapter process; a crash or hang is a
failed gate and the adapter restarts.

## 3. Phases and exit criteria

### Phase 1 — vertical slice (done)
* Rust core + engine + CLI; JSON-RPC adapter protocol; Python adapter.
* Mode B for Python numeric/byte kernels; exact Python→C lowering (checked
  int64, Python floor semantics, CPython float algorithms, fallback on raise).
* Verification V0–V5 (V5 = exhaustive enumeration over finite developer domains).
* Statistical benchmark engine; profiling, Amdahl, real-input capture.
* Beam search over lowering / hand-written / AI / flag candidates with failure feedback.
* AI providers: Anthropic, OpenAI-compatible, local command.
* Mode A `bfa tune` for any language (C/C++, Rust, Go presets).
* **Exit criteria met:** the example project's 8 kernels are optimized at V4/V5 with
  integration tests and replay passing; e2e tests show wrong, over-reading and
  precondition-inventing candidates rejected.

### Phase 1b — the fast-anything working model (done)

Phase 1 optimized kernels in isolation and emitted a drop-in module. Phase 1b
restructures the tool around the working model of fast-anything, so every
change, native or not, is a reviewable patch judged by the same rules:

| Phase 1 | Phase 1b | Why |
|---|---|---|
| `bfa optimize` writes `.bfa/` into the project | sessions over a frozen Git snapshot in `$BFA_HOME`; attempts with their own workspace, patch and evidence; `apply`/`undo` with hash checks | the project is untouched until a person installs a verified patch, and the install is reversible |
| native kernels are the only strategy | strategies: native port (lowering / lab search), same-language recipe, model, external agent, manual edit | many hot spots are algorithmic and need no native code |
| tests and replay run with candidates injected into one process | fresh original / control / trial checkouts; a replay adapter per checkout | compares real installations; the control measures noise and nondeterminism |
| the gate ladder decides | a pure `conclude` over checks, planted bugs and timings (rejected → slower/lacking → thin evidence → verified); levels are reported alongside | a single, testable rule set; "the tests could not tell" is no longer silently a pass |
| speedup per kernel through the call boundary | whole-workload timing against `max(control noise, min_gain)`, auto-extended when close; peak memory | the claim is about the program, not a microbenchmark |
| a drop-in `bfa_native.py` with pre-built libraries | `bfa_native/` as source (kernels, generated glue and header, manifest, build script) + an import hook; regenerated and compared at verify time | reviewable and rebuildable on the target machine; nothing opaque is committed |
| CLI only | CLI with `--json` results carrying next actions; an MCP server with the same tools, bound to one project; a Claude Code plugin (manifest, marketplace, `.mcp.json`, four skills) | Claude drives the whole loop and is itself the editor; only `apply`/`undo` touch the project |

Improvements over fast-anything that came with it:

* one Rust binary;
* contract-typed edge and random cases in the replay;
* survivor probing for planted bugs, so equivalent mutants are replaced
  instead of counted;
* peak memory from VmHWM;
* order-insensitive comparison for dicts and sets;
* per-kernel retry when a bundled port fails.
* **Exit criteria met:** end-to-end tests cover a port verified at V4,
  applied and undone byte for byte; a same-language recipe verified; an
  agent's wrong first edit rejected and its corrected edit verified after
  feedback; an over-reading kernel rejected by the guard-page harness and
  refused by `apply`; and the MCP server.

### Phase 1c — assembly is the artifact (done)

In Phase 1b, a port shipped `kernel.c` and the user's machine recompiled it, so
the verified instructions were not the ones that ran. Phase 1c makes the
assembly the artifact throughout:

| Phase 1b | Phase 1c | Why |
|---|---|---|
| the lab compiled C straight to an object; `kernel.s` was a side artifact | every candidate is compiled to `kernel.s`, and the object is assembled from that file alone | the lab measures and verifies the exact instructions |
| search = compiler flags + AI (C) | + constrained assembly mutations of the best kernel each generation (loop alignment on any arch; swaps of adjacent independent instructions in the innermost x86-64 loop under a conservative def/use model); AI answers must be complete assembly files (C/IR answers are rejected) and are shown the parent's | the original plan's step one for superoptimization, instead of the compiler's choice only |
| user candidates in C, LLVM IR or assembly | hand-written kernels are `.s` files (`.x86_64.`/`.aarch64.` in the name restricts one to its architecture) | the kernel is assembly from end to end |
| any faster finalist could win | an assembly edit must beat the kernel it edits (CI low > parent speedup) | do not ship a hand-unreadable diff for noise |
| the port ships `kernel.c`; `build.py` compiles it on the target | the port ships `kernel.s` byte for byte and no C kernel; a header comment states the extensions it needs and where it came from; `build.py` assembles it and skips other platforms | what runs is what was verified, and there is one kernel source to read and edit |
| no target check | the manifest `target` = arch, OS, ISA extensions, read from the assembly's own instructions (`isa.rs`: per-mnemonic and per-register tables for x86-64 and AArch64, cross-checked against compiler output at several `-march` levels; AVX-512/SVE count as their whole family, unknown instructions or bytes in code as every extension of the verifying CPU); the runtime keeps Python on any CPU without them; the audit rescans and fails if the manifest claims less | no SIGILL on another machine, no under-declared port passes, and no C is needed to know what assembly needs |
| sanitizers skipped for anything but C | during the search, sanitizers also run on the lowering an edited kernel was compiled from; `bfa verify` judges `kernel.s` with the guard-page harness | sanitizers instrument compiler input, not assembly |

* **Exit criteria met:** end-to-end tests show the search trying assembly
  edits, a port shipping `kernel.s` and no C with the right target, the
  runtime refusing a kernel whose extensions the CPU lacks or that was built
  for another architecture, a hand-written AVX kernel rejected while its
  manifest claims the baseline, and, once declared, rejected by the guard
  pages for reading past the end. Unit tests cover the def/use model,
  including the unsound swaps it must refuse, and the instruction scan
  against clang's output for x86-64 (baseline to `-march=native`) and
  AArch64 (baseline, LSE, FP16, SVE).
* **Still C at the end of 1c:** the boundary glue (`glue.c`) and the
  lowering's route to assembly (Python → C → `clang -S`). Phase 1d removed
  both.

### Phase 1d — straight to assembly, no C (done)

Phase 1c shipped assembly but still reached it through C: the lowering
emitted C and ran `clang -S`, and the CPython glue was a generated C file
compiled against Python's headers. The original plan's direct assembly
generation is now the only route:

| Phase 1c | Phase 1d | Why |
|---|---|---|
| Python → C → `clang -S` → `kernel.s` | Python AST → a small register-level IR (`bfa_asm.py`: virtual registers, overflow-checked arithmetic, NaN-correct float branches, loads and stores, calls into libm) → linear-scan register allocation → x86-64 (System V) or AArch64 (AAPCS64) assembly, ELF or Mach-O | the plan's direct assembly generation: BFA chooses every instruction, and each one traces back to a Python construct |
| `glue.c`, compiled against `Python.h` | `glue.s`, written by the same assembly writer. It holds the METH_FASTCALL entry, exact type checks, guards, conversion, fallback, write-back and stats. It uses only exported CPython symbols, and `PyInit` checks the few object layouts it reads against the running interpreter, refusing to import on a mismatch | a port contains no C at all; building it is `cc -c` twice and a link |
| compiler-flag search (`-O2`, `-O3`, `-march`, ...) | removed: nothing is compiled, so there are no flags. `[native] cpu` (`native`, `baseline`, `x86-64-v2/v3/v4`) is a policy checked against the instructions themselves | the search space is the assembly |
| a C harness, plus ASan/UBSan on the C the compiler started from | a Rust guard runner (`bfa __guard`, a child process) calls the kernel through a generated assembly trampoline that also checks every callee-saved register, the stack pointer and the floating-point control state | assembly gets the check C never needed: breaking the calling convention is the classic hand-written-assembly bug |
| `bfa_kernel.h` and a C prototype as the ABI | the ABI described register by register (`bfa contract`, the model's prompt, the comment heading every `kernel.s`); every argument travels in a register | the people and models writing kernels write assembly |

* **Code quality:** the IR rotates loops (one test before the loop, one
  conditional branch back at the bottom), uses immediates, lowers `//` and
  `%` by constants to shifts, masks or unchecked divides where Python's
  semantics allow, proves `range(i + 1, len(xs))` counters in bounds, uses
  the loop variable as the counter when the body never assigns it, and
  hoists loop-invariant work (constants, the abs/neg sign mask, loads in
  loops that neither store nor call, and only loads the first iteration
  reaches before any branch). The register allocator puts a two-address
  result in its first operand's register.
* **Beyond what the C route could do:** count loops over float lists and
  element-wise rewrites of a float list run as 2-lane SSE2 / Advanced SIMD
  (baseline instructions, NaN-correct predicates, per-lane counts added
  once with an overflow check, a scalar loop for the leftovers);
  `if test: n += c` adds the test's truth instead of branching; and `E & M`
  or `E % 2**k` evaluates `E` with wrapping arithmetic, using 32-bit
  multiplies below 32 bits, which stays exact. Timed through ctypes against
  clang -O2 on the Phase 1c C of the same semantics: count_eligible_bids
  about 16x faster, close_pairs about 2x, scale_in_place, sum_squares, dot,
  rms, fnv1a32 and collatz_steps the same (serial chains that exact
  semantics fix, or memory-bound). In the example project the lab measures
  the close_pairs kernel at about 110x the Python function, up from about
  50x.
* **Exit criteria met:** a Python test suite of 46 functions covers every
  lowered construct, including what loop-invariant code motion may and may
  not move, NaN-sensitive vector predicates, vector loops with leftovers,
  short second lists and zero divisors, and masked arithmetic past int64.
  Planted bugs (a wrong load-hoisting rule, a wrong x86 or AArch64 vector
  predicate, a vector loop running past the end, 32-bit multiplies under a
  63-bit mask) each make it fail. Each function is lowered for the host and assembled
  for x86-64 and AArch64 in both ELF and Mach-O. It is then run on random
  cases and compared with Python, both alone and through the assembly glue
  imported into CPython 3.11, 3.12 and 3.13. The glue's guards are tested
  directly: changed constants, shadowed builtins, the domain, aliasing and
  reference counts. End-to-end tests show a port verified at V4 with no C
  in it, and a hand-written kernel that clobbers `rbx` rejected by the guard
  harness.
* **Not verified on hardware** at the time: AArch64 and macOS output was
  assembled in the tests, and the AArch64 Linux kernels (not the glue) ran
  under qemu-user. Phase 1f runs everything on those machines.

### Phase 1e — AVX2 as a measured option, and a lanes gate (done)

* **AVX2 lowering.** On an x86-64 target with `simd = "avx2"`, the assembly
  writer makes vectors four lanes wide (`ymm`, `vbroadcastsd`, `vcmppd`,
  `vpsubq`, a horizontal sum through `vextracti128`), writes every other SSE
  instruction in its VEX form (checked: an SSE instruction without a VEX
  form is an error, not silently mixed in) and puts `vzeroupper` before
  every call and return. The lowering makes it only for a function with a
  vector loop; anywhere else it would be the baseline code needing a newer
  CPU.
* **Measured, not assumed.** Where the CPU has AVX2 and `[native] cpu`
  allows it, the lab seeds `lowering:avx2` next to `lowering`. Both go
  through every gate. A kernel that needs extensions another correct kernel
  does without ships only if its 95% CI lower bound beats the best of
  those. In the example project the close_pairs kernel goes from about 125x
  (SSE2) to about 165x (AVX2) the Python function, and the AVX2 kernel
  ships, with `target.features = ["avx", "avx2"]`.
* **Vector lanes and tails gate** (part of V2, in the lab and in `bfa verify`):
  every sequence length 0–33, then each lane-sensitive special value (NaN,
  ±0.0, ±inf, ±max, a subnormal; for ints 0, -1, the int64 limits and one
  past them) at each of 19 positions of an otherwise ordinary sequence.
  Random cases hit those combinations by chance; this gate hits all of
  them, for any kernel (SSE2, AVX2, a model's or a hand-written one). The
  cases also run in the guard-page harness, so every tail length meets the
  guard page.
* **Tested:** all 46 sample functions are written with the AVX2 writer
  (every SSE form translated). The 8 with vector loops get an AVX2 kernel,
  which is assembled for Linux and macOS and run on this machine against
  Python on random and lane cases. Planted bugs in the AVX2 code are each
  caught: a horizontal sum that drops the upper half, the second register
  loaded from the wrong offset, `!=` made false on NaN, `abs` done with
  `or`. In `bfa verify`, an AVX2 port with a broken horizontal sum, or with
  `<` made true on NaN, is rejected, and the unmodified AVX2 port is
  verified at V4. In both of those, the random differential cases caught
  the bug before the lanes gate ran.

### Phase 1f — macOS, and every platform in CI (done)

* **The CPU on macOS.** There is no `/proc/cpuinfo` there, so the lab saw no
  extensions and never tried AVX2. The engine now reads sysctl:
  `machdep.cpu.features`, `leaf7_features` and `extfeatures` on Intel Macs,
  and `hw.optional.*` on Apple Silicon (current `arm.FEAT_*` names and the
  older ones). It maps them to cpuinfo names with one table, which the port
  runtime shares, and a test checks that the two agree.
* **A lean runtime.** The first macOS run showed verification rejecting the
  port: the workload's peak memory grew 22–27%. Measured on the Macs, the
  cause was the runtime's imports (`json` with `re` and `enum`,
  `importlib.util`, and `subprocess` to run sysctl), about 3–4 MB in a 14 MB
  process (about 1% on Linux). Now the runtime imports only
  `importlib.machinery`. It reads the manifest from `_build/_kernels.py`,
  written by `build.py` with the exact `kernels.json` it came from and used
  only while that file is unchanged. It asks for the CPU only when a kernel
  needs extensions. On macOS it asks through the glue's own `sysctl(name)`,
  which calls `sysctlbyname` from assembly. The ported workload's peak
  memory is now within 0.5% of the same workload with ports disabled, on
  both Macs.
* **The runtime is audited.** Verification rejects a port whose
  `__init__.py` or `build.py` differs from the runtime BFA generates. The
  runtime decides which CPUs run a kernel, so it is part of what is
  verified.
* **CI** (`.github/workflows/ci.yml`) runs the Rust tests (gates, guard
  harness, end to end), the lowering and glue tests with 500 cases a
  function, and a port of the example that is built, imported and run with
  identical output, on Linux x86-64, Linux AArch64, macOS on Apple Silicon
  and macOS on Intel. The AArch64 glue, the Mach-O output, the macOS guard
  harness and the macOS CPU check now all run on real hardware.

### Phase 1g — twelve languages (done)

Everything above was written for Python. The engine now knows no language at
all: a language is a pack under `adapters/` ([LANGUAGES.md](LANGUAGES.md)),
and Ruby, JavaScript, PHP, Lua, R, Go, Java, C#, C, C++ and Rust have one.
They share the lowering and the assembly writer. Each has its own reader, glue
and runtime. A port reaches the program in the language's own way (an
extension, JNI, P/Invoke, `global_asm!`), and never through C.

What had to be settled for all of them:

* a kernel stands for one text of its function: it stops when the function is
  edited, and starts again when the edit is taken back;
* two ported libraries in one program, or one loaded twice, never answer for
  each other;
* a ported function stays the same function to the program: name, arity,
  documentation, pickling;
* native code is loaded only from where the project is;
* CI tests the oldest and the newest supported version of each language.

### Phase 1h — edits in the program's own language (done)

A comparison with fast-anything on its own examples
([COMPARISON.md](COMPARISON.md)) showed what a port cannot do. Most of those
programs are one script whose cost is a list searched again and again. BFA
found nothing in 13 of 14, because it only looked at functions a kernel could
replace. So:

* the profiles show every function of a program: scripts, methods, closures,
  generics, ES modules and TypeScript;
* a workload is measured in the process that its command starts, not in BFA's:
  scripts ask whether they are the program (`sys.nframe()`, `__FILE__`), and
  do nothing when something else loads them;
* time counts for the function whose text has the work, also where V8 inlined
  it into its caller or its time is all in a built-in method: JavaScript is
  profiled twice, as it is and without inlining;
* what a profiler takes itself is left out, so that a function does not look
  slower only because it is called often. A timer in a small function also
  keeps a compiler from inlining it: C, C++, C# and Rust programs run a second
  time without those timers;
* a program that ends itself in the middle of a function is measured too;
* a scan that finds nothing to do says where the time goes, and offers a
  workspace to edit the hottest function by hand;
* what an edit can gain is estimated for the whole command, with the time it
  takes to start or build the program;
* three built-in edits take repeated work out of a loop. They go by the
  structure of a function, and are written once for all languages but Python;
* a function whose calls cannot be replayed is judged by the whole program,
  and bugs planted in it show whether the program's output depends on it;
* Python functions without type hints get the types their calls passed;
* timings are compared in two ways, by rounds and by the fastest runs, because
  the machines that people measure on are busy.

### Phase 1i — number-heavy Python as people write it (done)

The next test was one that BFA had not been made for: 24 programs of
pyperformance ([COMPARISON.md](COMPARISON.md#programs-from-pyperformance)). It
could do nothing for any of them. Seven are loops over numbers, the very thing
that ports are for. But the numbers lie in objects, tuples and lists of lists,
the loops call small functions and methods, and the hot function often stands in
the script that is started. Six of the seven are 7 to 21 times as fast now:

* **Arguments of any shape.** The recorded calls say what the arguments look
  like. A second lowering for Python runs the function in the abstract with
  that shape, works the functions, methods, properties and operators that it
  calls in place, and leaves loops over numbers. Its kernel gets the numbers in
  flat arrays; the glue takes the arguments apart and puts back what changed.
* **Nothing taken for granted.** The glue compares the shape on every call, and
  sees whether each function, constant, class and built-in name that the kernel
  has built in is still the same. If not, the original runs.
* **The right function.** The profile says who calls whom, and BFA ports the
  outermost function whose kernel has the others built in.
* **Scripts.** A function of the script that is started can be ported, if the
  script has an `if __name__ == "__main__":`.
* **Memory.** A made-up number for the `n` in `[0.0] * n` means gigabytes. The
  contract names such parameters, and generated cases stay small there, or so
  large that no memory is found at once.
* **A start stays cheap.** This runtime does more than the first one, and CI on
  macOS rejected a port because a program of 15 MB grew by 16%. Measured on
  Linux, 1.1 of 1.8 MB came from compiling the runtime at every start, which
  Python does when it may not write bytecode. Now `build.py` writes it, and a
  test sees to it that a start compiles nothing of the runtime.
* **Tested against Python** by a systematic table of every operator, built-in
  function and use of a sequence, with edge values of every kind, and by putting
  other kinds of things into every place of the arguments. While this was
  written, also by functions made at random, and the tests themselves by bugs
  planted in the lowering and the glue, which they had to notice.

What is still missing for such programs: ports of methods, lists that grow and
shrink, lists and objects that a function makes and returns, iterators kept in
variables, and vector code.

### Phase 2 — breadth and stronger evidence
* More built-in edits, each with the same precondition as the present ones:
  every mention of the list is understood.
* Replay for multi-function edits through recorded call trees, not just the
  focus functions' own calls.
* **BFA-Bench**: a corpus of functions with known-correct and *known-buggy*
  candidates (overflow, NaN handling, -0.0, off-by-one, aliasing, reassociation).
  Primary metric: **false-accept rate** (must be 0 on the bug corpus);
  secondary: speedup and search cost. Every new gate or generator is evaluated
  against it.
* Richer types: str, dict, NumPy / buffer-protocol arrays (zero-copy), and
  objects, tuples and nested lists in languages other than Python.
* Proof backends beyond enumeration: bounded model checking of the kernel's
  assembly (lifted to an SMT model) against the lowering's IR, SMT for
  loop-free kernels. Proof results feed V5 with stated assumptions.
* Hardware counters (perf) in reports.
* Runtime dispatch / function multiversioning so one port carries per-ISA
  `kernel.s` variants (each verified on a machine that has the ISA), with
  the runtime picking the best one the CPU supports.
* Translation validation for assembly edits (e.g. symbolic execution of the
  edited loop against the kernel it edits) to go beyond testing.
* Wider and broader vectors: ship the baseline kernel next to an AVX2 one,
  chosen at import by CPU (today an AVX2 port runs the original Python on
  CPUs without AVX2); AVX-512 and SVE lowerings; int lists; reductions whose
  order Python does not fix (min, max, int sums).

### Phase 3 — Mode C-lite: modules
* Migrate a module with its internal call graph; native-to-native calls
  bypass the boundary.
* Exception and GC mapping made explicit in the contract; `--no-runtime`
  **fails** when the module needs GC or exceptions instead of dropping them.
* Integration verification by replaying recorded module-boundary traffic.

### Phase 4 — search depth
* Superoptimization of verified leaf kernels: stochastic search over
  instruction sequences (STOKE-style rewrites, not just reorderings),
  starting from the assembly the lab already ships, with the same verifier.
* Profile-guided optimization and cross-kernel fusion.

### Phase 5 — whole-application migration (Mode C)
Continuing the original plan's whole-repo steps, which stopped at
"Step 4 — Merge native components":

1. Profile and build the call graph.
2. Contract every boundary that will be crossed.
3. Migrate leaves first, each with fallback, each at ≥ V3.
4. **Merge native components**: install all winners together; run the
   project's tests and replay with the full set (implemented today: ports
   are bundled into one attempt and verified together, with a per-kernel
   retry); inspect cross-kernel fallback rates.
5. **Ship**: a reviewable patch (`bfa_native/` sources, contracts, build
   script, import hooks) or a standalone binary, plus the report.
6. **Monitor**: runtime fallback counters (`bfa_native.status()` today);
   re-verify automatically when the toolchain or CPU fingerprint changes.
7. **Retire the fallback** only for code paths proven (V5) on their full
   observed domain — and keep it available behind a flag.

## 4. Non-goals (for now)
* Changing floating-point semantics silently: tolerance must be approved in
  the contract, which also lets a kernel reassociate sums or use FMA.
* Claiming V5 from tests: V5 needs a proof (or exhaustive enumeration) and
  states its assumptions.
* Optimizing code with no measurable share of runtime: the Amdahl gate comes first.
