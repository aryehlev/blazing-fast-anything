# Behavioral contracts and verification

## Contracts

A contract is what a native implementation must preserve. `bfa contract
module.function` prints it; a port ships it as
`bfa_native/kernels/<symbol>/contract.json`, and its hash is part of every
candidate id and of the kernel manifest (`bfa_native/kernels.json`).

```json
{
  "function": "kernels.collatz_steps",
  "language": "python",
  "symbol": "bfa_kernels_collatz_steps",
  "params": [{"name": "n", "type": "bigint", "c_name": "n"}],
  "returns": "bigint",
  "facts": [
    {"id": "lang.py.int_unbounded", "provenance": "language", "text": "..."},
    {"id": "inferred.pure", "provenance": "inferred", "precondition": true, "text": "..."},
    {"id": "dev.domain.n", "provenance": "developer", "text": "`n` is restricted to: min 1, max 65536"}
  ],
  "domain": {"n": {"min": 1, "max": 65536}},
  "equal_len": [],
  "compare": {"float_ulps": 0, "float_rel": 0.0, "nan_equal": true},
  "approved": []
}
```

### Provenance

| Provenance | Meaning | Can a candidate rely on it? |
|---|---|---|
| `language` | follows from the source language's semantics (Python ints are unbounded, `//` floors, floats are binary64 without contraction, ...) | yes — these are obligations as much as facts |
| `inferred` | derived by static analysis; may be wrong | only if **runtime-guarded** (`guarded`: the glue re-checks it on every call, e.g. a module constant's value), a **precondition** of the method itself (`precondition`: e.g. purity, which differential testing exercises), or **approved** by the developer (`approve = [...]` in `bfa.toml`) |
| `developer` | stated in `bfa.toml` (domain, equal-length groups, float tolerance, approvals) | yes |

Candidates declare the facts they rely on (AI: the `assumptions` list in the
answer's JSON block; hand-written: a `bfa:assumes id, id` comment). The
assumption audit fails a candidate that cites an unknown fact or an inferred
fact that is neither guarded, a precondition, nor approved. This is how
"AI cannot simply invent a convenient precondition" is enforced.

### Developer configuration

```toml
[[kernel]]
function = "kernels.dot"
equal_len = [["a", "b"]]            # sequences always have equal length
approve = ["inferred.something"]     # accept an inferred fact
[kernel.domain.a]
min = -1e6                           # element bounds for sequences
max = 1e6
max_len = 100000
allow_nan = false
[kernel.compare]                     # approve float tolerance (unlocks FMA/reassociation flags)
float_ulps = 4
```

With the Python adapter, domain and equal-length restrictions are **enforced
by the boundary glue**: calls outside them run the original. They narrow where
native code applies; they never make the program wrong.

## Comparison

Outcomes are compared exactly by default: same return value (ints by value,
floats bit-for-bit except that any NaN equals any NaN), same post-call state of
mutable arguments, same exception type, and a native timeout where the
reference returns is a failure. A reference timeout makes the case
inconclusive. A float tolerance must be approved in the contract.

## Gates and levels

These are the native lab's gates: they judge a kernel's assembly against the
contract. Every candidate is judged as its `kernel.s`, the file a port
ships (the lowering is generated as assembly by the compiler; hand-written
and model-written kernels are assembly). `bfa verify` re-runs them on the kernel in the attempt's patch and
then judges the whole change (tests, replay of captured calls, planted bugs,
workloads, timing); see the README.

| Gate | What it does | Run for |
|---|---|---|
| Compilation & ABI | generate `kernel.s` (for the lowering), assemble it, link with the glue built against the generated header, check the exported symbol | every candidate |
| Assumption audit | declared assumptions ⊆ usable contract facts | every candidate |
| Guard-page harness | a separate C driver calls the kernel on the corpus with inputs flush against `PROT_NONE` pages and read-only inputs `mprotect`ed; NULL for empty sequences | every candidate (before it is ever loaded in-process) |
| Differential | randomized + captured + benchmark inputs vs. the reference | every candidate |
| Edge cases & fuzzing | boundary values, special floats, empty/one-element, beyond-int64, then mutation fuzzing | every candidate |
| Held-out differential | a fresh seed and longer inputs, never seen by the search | finalists |
| ASan/UBSan | the lowering the compiler started from, rebuilt with sanitizers (not possible for hand-written or model-written assembly, nor for a port's `kernel.s` in `bfa verify`) | finalists in the search |
| Formal / exhaustive | every input of a finite developer domain | finalists |
| Project tests | `[checks] test` in the trial checkout with the port built (must pass on the original first) | `bfa verify` |
| Replay + workloads | captured calls, generated cases and the workloads' output, original vs trial | `bfa verify` |

| Level | Requires |
|---|---|
| V0 Builds | Compilation & ABI |
| V1 Differential | + assumption audit, differential |
| V2 Hardened | + edge cases & fuzzing |
| V3 Memory-safe | + guard-page harness (and sanitizers if they ran, which must pass) |
| V4 Integrated | + project tests and/or replay passed in `bfa verify` (at least one ran, none failed) |
| V5 Proven | + formal/exhaustive equivalence over the declared domain |

A failed gate caps the level below it; a skipped gate is reported with its
reason. `[native] min_level` (default V3) is the minimum kernel level for a
port; below it the attempt is inconclusive.

## Benchmarks

Two different measurements are made. The lab's microbenchmark (below) ranks
kernels during the search; a kernel must beat the original by
`[native] min_kernel_gain` to be proposed. Whether a change ships is decided
only by `bfa verify`, which times the real workloads (original, control and
trial checkouts, interleaved) against the bar `max(control noise, min_gain)`.

* The candidate and the original are timed through the same call path
  (including the language boundary), in the same process, in interleaved
  rounds with randomized order, after calibration and warm-up.
* Inputs are real arguments captured from the workload when available.
* The speedup is the ratio of medians (configurable) with a bootstrap
  confidence interval; a Mann–Whitney U test guards against noise; the
  relative noise (MAD/median) is reported and acts as a floor.
* A kernel is kept only if the CI lower bound exceeds
  `1 + max(min_kernel_gain, noise)` and p < 1 − confidence.
* The fallback rate on benchmark inputs is reported: a fast kernel that
  mostly falls back is visible as such.
