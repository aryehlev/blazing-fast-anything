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
  "params": [{"name": "n", "type": "bigint"}],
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
[kernel.compare]                     # approve a float tolerance (lets a kernel reassociate sums or use FMA)
float_ulps = 4
```

With the Python adapter, domain and equal-length restrictions are **enforced
by the boundary glue**: calls outside them run the original. They narrow where
native code applies; they never make the program wrong. Where the kernel's
parameters are parts of the arguments (next section), they are named as the
contract names them (`A_height`).

### Arguments that are not numbers

A Python function may take objects, tuples, lists of lists and arrays, and
call other functions of the project. Its kernel gets the numbers in them, and
the contract is the kernel's. This is the one of an LU factorization, whose
matrix is an object with a list of rows (some fields left out):

```json
{
  "function": "run_benchmark.LU_factor",
  "params": [
    {"name": "A_data_n", "type": "bigint"},
    {"name": "A_data_i", "type": "mut_slice<bigint>"},
    {"name": "A_height", "type": "bigint"},
    {"name": "A_width", "type": "bigint"},
    {"name": "pivot", "type": "mut_slice<i32>"},
    {"name": "array_d_rows", "type": "slice<bigint>"},
    {"name": "array_d_f64", "type": "mut_slice<f64>"}
  ],
  "returns": "void",
  "block": true,
  "structure": {"A_data_n": "all", "A_data_i": "all", "array_d_rows": "all", "array_d_f64": "length"},
  "adapter": {
    "called_with": "(A: ArrayList(data: list[array('d')], height: int, width: int), pivot: array('i')) -> None"
  }
}
```

| Field | Meaning |
|---|---|
| `block` | there are more arguments than registers, so the kernel gets the address of a block with one 8-byte word for each. `bfa contract` lists the words by their offsets |
| `structure` | the parameters that say how the arguments hang together: `all` of their values, or only their `length`. Here every inner list or array is a row, all rows lie in one array (`array_d_f64`), `array_d_rows` says where each begins, and `A_data_i` holds the numbers of the matrix's rows. Random numbers there describe no matrix. So generated cases take the structure from calls that exist, larger and smaller ones, and vary the numbers in them |
| `sizes` | not in this one: the parameters whose numbers decide how much memory the kernel makes (`[0.0] * n`, `bytearray(1 << bits)`), as `{"n": {"most": 64, "huge": true}}`. The original makes at least as much, so a random number there would mean gigabytes. Generated cases keep to ±`most`: 64, or 12 for an exponent. With `huge` some have a number from 2⁶² on as well: no memory is found for that, at once, and the kernel has to hand the call back |
| `adapter.called_with` | what the workload's calls passed: the signature that `scan` shows |
| `adapter.layout` | where in the arguments each of the kernel's parameters comes from |
| `adapter.links` | what the kernel has built in: functions and methods with their text, constants, class attributes |

Three facts come with such a contract, all of them checked by the glue on
every call: `inferred.types` (the shape of the arguments), `inferred.layout`
(which parts of them the kernel gets) and `inferred.helpers` (what it calls,
as that was when it was verified).

A function that BFA cannot lower itself, in any language, has no `sizes`. If
words in its source make memory (`bytearray(`, `new `, `vec!`, `x ** n`, …),
generated cases keep all its integers to ±64, unless the developer's domain
says more.

## Comparison

Outcomes are compared exactly by default: same return value (ints by value,
floats bit-for-bit except that any NaN equals any NaN), same post-call state of
mutable arguments, same exception type, and a native timeout where the
reference returns is a failure. A reference timeout makes the case
inconclusive. A float tolerance must be approved in the contract.

## Gates and levels

These are the native lab's gates: they judge a kernel's assembly against the
contract. Every candidate is judged as its `kernel.s`, the file a port
ships. All of them are written as assembly: the lowering writes it straight
from the Python function, and hand-written and model-written kernels are
assembly files. Nothing is compiled. `bfa verify` re-runs the gates on the
kernel in the attempt's patch and
then judges the whole change (tests, replay of captured calls, planted bugs,
workloads, timing); see the README.

| Gate | What it does | Run for |
|---|---|---|
| Assembly & ABI | read the instructions: they must exist on this CPU and be allowed by `[native] cpu`; assemble `kernel.s` and the generated `glue.s`, link them, check the exported symbol | every candidate |
| Assumption audit | declared assumptions ⊆ usable contract facts | every candidate |
| Guard-page harness | a child process (`bfa __guard`) calls the kernel on the corpus through an assembly trampoline. Inputs sit flush against `PROT_NONE` pages, read-only inputs are `mprotect`ed, empty sequences are NULL, and the result buffer has exactly its size. Canaries in every callee-saved register (rbx, rbp, r12–r15; x19–x29, d8–d15), the stack pointer and the floating-point control state (MXCSR, x87 CW, DF; FPCR) are checked after every call | every candidate (before it is ever loaded in-process) |
| Differential | randomized + captured + benchmark inputs vs. the reference | every candidate |
| Edge cases & fuzzing | boundary values, special floats, empty/one-element, beyond-int64, then mutation fuzzing | every candidate |
| Held-out differential | a fresh seed and longer inputs, never seen by the search | finalists |
| Formal / exhaustive | every input of a finite developer domain | finalists |
| Project tests | `[checks] test` in the trial checkout with the port built (must pass on the original first) | `bfa verify` |
| Replay + workloads | captured calls, generated cases and the workloads' output, original vs trial | `bfa verify` |

| Level | Requires |
|---|---|
| V0 Builds | Assembly & ABI |
| V1 Differential | + assumption audit, differential |
| V2 Hardened | + edge cases & fuzzing |
| V3 Memory-safe | + guard-page harness (memory and calling convention) |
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

Both run in rounds: each runs everything once, one right after the other, in
random order. All that a busy machine can do to a run is to slow it down, and
there are two ways to see past that:

* **by rounds**: the median of the rounds' own ratios. A machine that is slow
  for longer than a round takes slows all of the round;
* **by the fastest runs**: the ratio of the 10th percentiles. Where the machine
  is slow for moments, some runs are spared.

`bfa verify` uses the way in which original and control, which are the same
code, differ less. The choice never looks at the trial. A gain must also show
in the rounds' median: one that only the fastest runs have does not count.
In simulations of twelve kinds of noise, a change that gains nothing is called
faster in at most 1.1% of the cases (the confidence interval allows 2.5%). A
change that is 1.3x faster, on a machine whose slow moments are about as long
as a run, is recognised in 99%; comparing the medians of all runs found 37%.
The lab, which has no control, compares by rounds.

* The candidate and the original are timed through the same call path
  (including the language boundary), in the same process, in interleaved
  rounds with randomized order, after calibration and warm-up.
* Inputs are real arguments captured from the workload when available.
* The speedup is the median of the rounds' ratios, with a bootstrap
  confidence interval. Wilcoxon's signed-rank test guards against chance, and
  the spread of the ratios (MAD) is reported as noise and acts as a floor.
  (`[native.bench] metric = "p90"` or `"mean"` compares that figure of all
  samples instead, with a Mann–Whitney U test.)
* A kernel is kept only if the CI lower bound exceeds
  `1 + max(min_kernel_gain, noise)` and p < 1 − confidence.
* The fallback rate on benchmark inputs is reported: a fast kernel that
  mostly falls back is visible as such.
