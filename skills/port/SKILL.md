---
name: port
description: Move a measured numeric or byte-processing hot function into a verified native kernel that ships as assembly, with BlazinglyFastAnything (the bfa MCP tools), or judge whether a port is worth it. Use when a bfa scan marks a target as portable or the user asks for a native or assembly speedup.
---

# Port a hot function to a native kernel

1. Start from a scan (`bfa:profile`). A target shows `native: true` when its
   types fit the kernel ABI: lists of int or float, bytes, bytearray, and int,
   float or bool scalars. `lowerable: true` means BFA can lower it exactly,
   straight to assembly (no C and no compiler in between). If the time is in
   I/O or in callees, say so: a port will not help.
2. Call `bfa_contract` with the function to see what a kernel must preserve:
   its types, facts with their provenance, and any developer domain.
3. Call `bfa_go` with `port: true` and the `focus`. It runs the lab search
   and packages the winner into `bfa_native/`, then verifies the whole
   patch. The search covers:
   * the exact lowering, written by BFA directly as assembly;
   * on a CPU with AVX2 that `[native] cpu` allows, the same lowering with
     four-lane AVX2 vectors (`lowering:avx2`), for functions with a vector
     loop. It ships only if clearly faster than the best kernel needing
     fewer extensions: the log's `kernels needing avx avx2:` line says so;
   * assembly-level edits (loop alignment, and swaps of independent
     instructions);
   * the user's hand-written `.s` kernels;
   * a model writing assembly, if one is configured.

   Report the verdict, the level (a port needs at least `[native]
   min_level`, V3 by default) and the workload speedup. Also say whether an
   assembly edit won, or the unedited lowering shipped (the stderr log has
   an `assembly edits:` line), and whether the AVX2 kernel shipped.
4. To write or tune a kernel yourself, call `bfa_prepare` with `port: true`
   and the `focus`. In `data.workspace`, the kernel is
   `bfa_native/kernels/<symbol>/kernel.s`: the assembly that is verified and
   shipped, and the only kernel source. Edit it directly; do not add C or
   any other source language. Keep the global symbol and the kernel ABI its
   header comment states register by register (`bfa_contract` prints it
   too): which register holds each argument, the status in `eax`/`w0`, and
   the callee-saved registers, stack pointer and floating-point control
   state to preserve. Use GNU assembler syntax, AT&T on x86-64.
   * `bfa_native/kernels.json` `target.features` must list every
     instruction-set extension your instructions use (cpuinfo names, such as
     `avx2`, `fma`, `bmi2`). Verification reads the instructions and names
     any missing extension, so copy the list it prints. Do not put
     instructions in `.byte`/`.inst` data: they count as needing every
     extension of the CPU.
   * `glue.s` (the CPython glue, also assembly) is regenerated during
     verification and must match: do not edit it.
   * The only calls a kernel may make are to libm.

   Return `BFA_FALLBACK` (1) for any input you do not handle exactly. The
   original Python then runs, so overflow, bigints and exceptions stay
   correct. If the kernel relies on a contract fact, declare it in a
   `bfa:assumes <fact id>` comment (`#` or `//`). Then call `bfa_verify`.
   The guard-page harness names any register the kernel failed to
   preserve.
5. Read the native checks: the guard-page harness, differential and
   edge-case gates, the vector lanes and tails gate (every sequence length
   0–33 and special values at every position: where hand-written vector
   loops and their tails usually break), and exhaustive proof for finite
   domains. Also check
   the replay's native call count, which shows the kernel actually ran.
   Compare with a same-language attempt (`bfa:optimize`) when a simpler fix
   might do as well.
6. Call `bfa_apply` only when asked. It assembles and links the kernels
   and their glue with `python3 bfa_native/build.py` (an assembler driver
   such as `cc` is all it needs). Tell the user to run that command on each
   machine that runs the code.
   * A kernel runs only on the architecture and OS it was verified on, and
     only on CPUs that have its `target.features`. Everywhere else the
     Python stays, and `bfa_native.status()` says `unsupported-cpu`.
     Mention this when the kernel uses extensions beyond the baseline (an
     AVX2 kernel runs the original Python on CPUs without AVX2; `[native]
     cpu = "baseline"` keeps ports on every CPU of the architecture).
   * `BFA_DISABLE=1` turns every port off.
   * `bfa_native.status()` shows the calls and fallbacks of each kernel.
