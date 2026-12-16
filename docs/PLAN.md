# BFA — refined plan

This revises the original BlazinglyFastAnything design. The architecture is
kept (adapters → profiler/behavior extraction → optimization engine → native
codegen → verifier + benchmark engine → output). What changes is the
*order* in which it is built and the *spine* it is built around: the trust
boundary and the evidence each result carries. Phase 1 of this plan is
implemented in this repository.

## 1. What changed, and why

| Original plan | Refined plan | Why |
|---|---|---|
| Verification is a stage after generation | Verification is the spine: a small trusted core judges evidence produced by untrusted parts | With AI in the loop, generation is cheap and unreliable; the product is the judgement. Keeping the judge small (no I/O, deterministic) is what makes its verdicts trustworthy. |
| Native code must match the original everywhere | **Guarded native with fallback**: a kernel covers a verified envelope; generated boundary glue routes everything else to the original | Exact equivalence for all inputs is impossible for most dynamic-language code (bignums, exceptions, subclasses). Equivalent-on-envelope + exact fallback is achievable, testable and fast. It also makes developer preconditions *safe*: the glue enforces them. |
| Modes A, B, C side by side | **B first, then A, then C-lite, then C** | Mode B (hot functions) captures most of the Amdahl value at the lowest risk. Mode C (transpile) has the largest semantic surface (GC, exceptions, reflection) and the weakest verification story; it comes last and must fail loudly rather than drop semantics. |
| Behavior extraction | **Contract-first**, every fact with provenance (`language` / `inferred` / `developer`), candidates must declare what they rely on | Prevents "AI invents a convenient precondition". Inferred facts are usable only if runtime-guarded or explicitly approved. |
| Benchmark the function | **Benchmark through the real boundary** | Measured on CPython 3.13: a Python loop costs ~42 ns/element, but a ctypes shim (array('q') conversion ~22 ns + type scan ~15 ns per element) would erase most of a native speedup. Hence generated extension-module glue, and speedups measured *including* conversion. |
| Evaluate every candidate fully | **Cheap-first evaluation economy** | Most candidates die in milliseconds (build, assumption audit, guard-page harness, differential). Sanitizers, test suites, replay, proofs and long benchmarks are spent only on finalists. |
| Differential testing | **Plus held-out re-verification** | The search (and the AI) adapt to the corpus they see. Finalists are re-verified on a fresh seed nothing in the search has seen, so a candidate cannot overfit the tests. |
| Beam search, evolutionary, superoptimizer from the start | **Beam search + compiler flags + AI first; superoptimizer later** | Superoptimizers (STOKE/Souper-class) are expensive and narrow; they pay off on small leaf kernels once the loop around them works. |
| Results | **Content-addressed and reproducible** | Candidate id = hash(contract, toolchain + CPU fingerprint, source, flags). Seeds are recorded. A kernel tuned for one CPU is never silently reused on another. |
| Speedup numbers | **Claims with error bars** | Interleaved randomized-order runs, bootstrap CI on the ratio of medians, Mann–Whitney p-value, noise floor, real captured inputs, fallback rate reported. A winner's CI lower bound must clear `min_improvement` and noise. |

## 2. Trust boundary

```
            untrusted producers                         trusted core (bfa-core)
  ┌────────────────────────────────────┐      ┌───────────────────────────────────┐
  │ language adapters (own process)    │      │ types & ABI v1                    │
  │ exact lowering · hand-written · AI │ ───▶ │ contracts + assumption audit      │
  │ compilers, assemblers, linkers     │ evid.│ input generators (seeded)         │
  │ search strategy                    │      │ outcome comparison                │
  │ harnesses, sanitizers, test suites │      │ statistics · level ladder · Amdahl│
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

### Phase 2 — breadth and stronger evidence
* **BFA-Bench**: a corpus of functions with known-correct and *known-buggy*
  candidates (overflow, NaN handling, -0.0, off-by-one, aliasing, reassociation).
  Primary metric: **false-accept rate** (must be 0 on the bug corpus);
  secondary: speedup and search cost. Every new gate or generator is evaluated
  against it.
* Second and third adapters (Node.js via N-API, JVM via JNI/Panama or Go via
  cgo) to prove the protocol is language-agnostic.
* Richer types: str, dict/struct-of-arrays, NumPy / buffer-protocol arrays
  (zero-copy), tuples as multi-return.
* Proof backends beyond enumeration: bounded model checking of the C kernel
  against the lowered reference (CBMC/ESBMC), Alive2 for IR-level rewrites,
  SMT for loop-free kernels. Proof results feed V5 with stated assumptions.
* Hardware counters (perf) in reports; noise-aware scheduling (CPU pinning,
  frequency checks).
* Runtime dispatch / function multiversioning so one artifact carries
  per-ISA variants (each verified separately).

### Phase 3 — Mode C-lite: modules
* Migrate a module with its internal call graph; native-to-native calls
  bypass the boundary.
* Exception and GC mapping made explicit in the contract; `--no-runtime`
  **fails** when the module needs GC or exceptions instead of dropping them.
* Integration verification by replaying recorded module-boundary traffic.

### Phase 4 — search depth
* Superoptimization of verified leaf kernels (stochastic search over
  instruction sequences, with the same verifier).
* Profile-guided optimization and cross-kernel fusion.

### Phase 5 — whole-application migration (Mode C)
Continuing the original plan's whole-repo steps, which stopped at
"Step 4 — Merge native components":

1. Profile and build the call graph.
2. Contract every boundary that will be crossed.
3. Migrate leaves first, each with fallback, each at ≥ V3.
4. **Merge native components**: install all winners together; run the
   project's tests and replay with the full set (implemented today as the
   integration gate); inspect cross-kernel fallback rates.
5. **Ship**: drop-in module or standalone binary, plus artifacts (kernel
   sources, assembly, LLVM IR, contracts) and the report.
6. **Monitor**: runtime fallback counters (`stats()` on every kernel today);
   re-verify automatically when the toolchain or CPU fingerprint changes.
7. **Retire the fallback** only for code paths proven (V5) on their full
   observed domain — and keep it available behind a flag.

## 4. Non-goals (for now)
* Changing floating-point semantics silently: tolerance must be approved in
  the contract, which also unlocks reassociation/FMA flags.
* Claiming V5 from tests: V5 needs a proof (or exhaustive enumeration) and
  states its assumptions.
* Optimizing code with no measurable share of runtime: the Amdahl gate comes first.
