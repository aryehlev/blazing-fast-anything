# BlazinglyFastAnything (BFA)

Make existing software faster **with evidence**. BFA finds the hot functions
in a program, generates native replacements (deterministic lowering, your own
hand-written kernels, AI models, compiler-flag search), and ships one only if
it is both *proven or tested equivalent* to the original and *measurably
faster* through the real call path. Every result comes with a verification
level, the assumptions it relies on, and a confidence interval.

```
$ bfa -C examples/python-kernels optimize
kernels.close_pairs          optimized  V4   49.42x [95% CI 47.56x–51.27x, p=1.41e-11, noise 8.0%]
kernels.count_eligible_bids  optimized  V4    6.98x [95% CI 6.70x–7.15x,  p=1.41e-11, noise 5.7%]
kernels.scale_in_place       optimized  V4    3.09x [95% CI 3.06x–3.12x,  p=1.41e-11, noise 2.4%]
kernels.sum_squares          optimized  V4   10.54x [95% CI 10.39x–10.73x, p=1.41e-11, noise 2.5%]
kernels.collatz_steps        optimized  V5   51.02x [95% CI 47.24x–55.21x, p=1.41e-11, noise 13.8%]
kernels.fnv1a32              optimized  V4    7.64x [95% CI 7.28x–7.79x,  p=1.41e-11, noise 4.5%]
kernels.rms                  optimized  V4    8.96x [95% CI 8.84x–9.11x,  p=1.41e-11, noise 2.6%]
kernels.dot                  optimized  V4    7.02x [95% CI 6.80x–7.23x,  p=1.41e-11, noise 5.1%]

Amdahl estimate for the workload: 1.92x (48% less CPU)
measured end to end: 0.111s → 0.080s (1.40x)

drop-in module: examples/python-kernels/.bfa/out/python/bfa_native.py
  import bfa_native; bfa_native.install_all()
```

(One run on a 4-core Xeon at 2.1 GHz with clang 18 and CPython 3.13. Kernel
speedups are measured through the Python call boundary, including argument
conversion. The end-to-end figure includes interpreter start-up and the
workload's own Python code, which is why it is lower than the Amdahl estimate.)

## What it does today (Phase 1)

| Capability | Status |
|---|---|
| **Mode B — native hot functions** for Python (lists of int/float, bytes, bytearray, int/float/bool scalars) | working |
| **Mode A — build/runtime tuning** for any language with build/test/bench commands (`bfa tune`, presets for C/C++, Rust, Go) | working |
| Profiling + Amdahl estimates, real-input capture from a workload | working (Python) |
| Verification ladder V0–V5 (build, assumption audit, guard-page harness, differential, edge/fuzz, ASan/UBSan, held-out re-verification, project tests, application replay, exhaustive proof over finite domains) | working |
| Statistical benchmarking (interleaved, randomized order, bootstrap CI, Mann–Whitney, noise floor) | working |
| Candidate generators: exact Python→C lowering, hand-written C / assembly / LLVM IR, AI (Anthropic, OpenAI-compatible, any local command), compiler-flag search | working |
| Beam search with verification-guided AI repair (rejected candidates' counterexamples go into the next prompt) | working |
| Language-agnostic adapter protocol (JSON-RPC over stdio) | working; Python adapter included |
| Mode C — transpiling whole modules/applications | **not yet** (see [docs/PLAN.md](docs/PLAN.md)) |
| SMT / Alive2 / superoptimizer backends | **not yet** |

## How it decides

```
profile → hot functions (Amdahl gate) → behavioral contract → capture real inputs
  → seeds: exact lowering · your candidates · AI
  → cheap gates for every candidate: build/ABI · assumption audit · guard-page harness
                                     · differential · edge cases + fuzzing · short benchmark
  → beam search: compiler-flag mutations + AI mutations fed with failures
  → finalists only: held-out re-verification (fresh seed) · ASan/UBSan · project tests
                    · application replay · exhaustive proof · long benchmark
  → winner, or the original if nothing is both correct and significantly faster
  → drop-in module + kernel.c/.s/.ll + contract.json + report.md/json
```

* **Trusted core, untrusted producers.** `bfa-core` is small, deterministic
  and does no I/O: it holds the contract, the input generators, the
  comparison rules, the statistics and the level ladder. Compilers, adapters,
  AI models and the search only produce evidence.
* **Guarded native with fallback.** A native kernel covers a verified
  envelope; the generated boundary glue routes everything else — wrong types,
  ints beyond int64, inputs outside the developer's declared domain, results
  that would overflow or raise — to the original function. Correct for every
  input is "equivalent on the envelope + exact fallback outside it".
* **No invented preconditions.** Every contract fact has a provenance
  (`language`, `inferred`, `developer`). Candidates must declare the facts they
  rely on; anything not in the contract, or inferred and neither runtime-guarded
  nor approved, fails the assumption audit.
* **Speedups are claims with error bars.** A winner needs a confidence
  interval whose lower bound clears both `min_improvement` and the measured
  noise, and a significant rank test, on real captured inputs where available.

## Quick start

Requirements: Rust 1.82+, a C compiler (clang recommended; gcc or clang with
sanitizer runtimes enables the ASan/UBSan gate), Python 3.9+ with headers for
the Python adapter.

```sh
cargo build --release
export PATH="$PWD/target/release:$PATH"

cd examples/python-kernels
bfa discover                 # what can go native, and why not
bfa contract kernels.dot     # the behavioral contract a kernel must satisfy
bfa profile                  # where time goes + Amdahl what-ifs
bfa optimize                 # search, verify, benchmark, emit
bfa report                   # .bfa/report.md

# check a hand-written kernel against everything
bfa verify kernels.sum_squares candidates/sum_squares_wide.c --flags="-O3 -march=native"

# Mode A on any project with build/test/bench commands
bfa -C ../c-tune tune
```

Use the result without BFA installed:

```python
import bfa_native            # from .bfa/out/python (copy it next to your code)
bfa_native.install_all()     # BFA_DISABLE=1 turns it off
```

## Configuration

`bfa init` writes a commented `bfa.toml`. The important parts:

```toml
[project]
adapter = "python"                      # or a command speaking the adapter protocol
test_command = "python3 -m pytest -q"   # V4: runs with each finalist installed
replay_command = "python3 app.py"       # V4: stdout must be identical; also timed end to end
workload = "app.py"                     # profiled in-process; real inputs captured from it

[objective]
min_improvement = 0.10                  # ship only if ≥10% faster (and above noise)
min_level = "V3"

[ai]
provider = "anthropic"                  # none | anthropic | openai | command

[[kernel]]
function = "kernels.collatz_steps"
[kernel.domain.n]                       # developer-approved input domain, enforced at the boundary
min = 1
max = 65536
```

### AI providers

AI output is treated like any other untrusted candidate.

* `anthropic` calls the Messages API (default model `claude-opus-5-5`,
  `effort = "high"`). It enables **server-side refusal fallbacks**
  (`fallbacks: "default"` with the `server-side-fallback-2026-07-01` beta), so
  a request the primary model declines is retried on a fallback model instead
  of failing the generation. Credentials: `ant auth login   # or set ANTHROPIC_API_KEY`
  (an `ANTHROPIC_AUTH_TOKEN` bearer token also works). Secrets are passed to
  curl on stdin, never on the command line.
* `openai`: any OpenAI-compatible chat-completions endpoint (`base_url`, `model`, `api_key_env`).
* `command`: any local tool; the prompt arrives on stdin and in `$BFA_PROMPT_FILE`.

The model sees the contract, the ABI header, the target CPU, the current best
candidate with its assembly and llvm-mca estimate, and the reasons earlier
candidates were rejected. It never sees the held-out verification seed.

## Verification levels

| Level | Earned by |
|---|---|
| V0 Builds | compiles and links against the generated ABI header; exported symbol checked |
| V1 Differential | identical outcomes (return value, mutations, exception type, timeouts) on randomized, captured and benchmark inputs |
| V2 Hardened | edge cases (boundaries, ±0.0, NaN, ±inf, empty, int64 limits, beyond int64) and mutation fuzzing |
| V3 Memory-safe | guard-page harness (inputs flush against PROT_NONE, read-only inputs `mprotect`ed); ASan+UBSan for C finalists |
| V4 Integrated | the project's own tests and/or application replay pass with the kernel installed |
| V5 Proven | equivalent on *every* input of the declared domain (today: exhaustive enumeration of finite domains) |

A level is earned only if every gate up to it passed and none failed.
Finalists are re-verified on a fresh held-out seed that the search never saw.

## Repository layout

```
crates/bfa-core     trusted core: types, values, contracts, generators, comparison, stats, levels, Amdahl
crates/bfa-engine   adapters client, toolchain, codegen, harness, AI providers, search, reports, Mode A
crates/bfa-cli      the `bfa` binary and end-to-end tests
adapters/python     Python adapter (analysis, exact lowering, CPython glue, runtime)
examples/           python-kernels (Mode B), c-tune (Mode A)
docs/               PLAN.md (the refined plan), ADAPTER_PROTOCOL.md, CONTRACTS.md
```

## Testing

```sh
cargo test --workspace          # unit tests + end-to-end (needs python3 and a C compiler)
```

The end-to-end tests run the optimizer on a copy of the example with a
scripted AI that first returns a wrapping-overflow kernel (caught by
differential testing), then one citing an invented precondition (caught by
the assumption audit), then a correct one; they also check that a one-element
over-read is caught by the guard-page harness, that the finite domain yields a
V5 proof, and that the emitted module works stand-alone, including fallback
for big ints.
