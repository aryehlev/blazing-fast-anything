---
name: port
description: Move a measured numeric or byte-processing hot function into a verified native kernel that ships as assembly, with BlazinglyFastAnything (the bfa MCP tools), or judge whether a port is worth it. Use when a bfa scan marks a target as portable or the user asks for a native or assembly speedup.
---

# Port a hot function to a native kernel

Ports work for Python, Ruby, JavaScript, PHP, Lua, R, Go, Java, C#, C, C++ and
Rust. The steps are the same; what is named for Python below has its
counterpart in the other languages.

1. Start from a scan (`bfa:profile`). A target shows `native: true` when its
   types fit the kernel ABI: arrays of integers or floats, byte strings, and
   integer, float or bool scalars. In Python the numbers may also be in
   objects, tuples, lists of lists and `array`s. The project's own functions,
   methods and properties that such a function calls become part of its
   kernel, so port the function that BFA names, not the small ones it calls.
   `lowerable: true` means BFA can lower it exactly, straight to assembly (no
   C and no compiler in between). If the time is in I/O or in calls that no
   kernel can take in, say so: a port will not help. In a language without
   type annotations, the reason a function is not lowerable may be a missing
   type comment: offer to add it.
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
   * `glue.s` (the glue to the language's runtime, also assembly) is
     regenerated during verification and must match: do not edit it.
   * The only calls a kernel may make are to libm.

   Return `BFA_FALLBACK` (1) for any input you do not handle exactly. The
   original function then runs, so overflow, bigints and exceptions stay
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
   and their glue (an assembler driver such as `cc` is all that needs), and
   its result names the build command, `data.build` (Python:
   `python3 bfa_native/build.py`). Tell the user to run that command on each
   machine that runs the code.
   * A kernel runs only on the architecture and OS it was verified on, and
     only on CPUs that have its `target.features`. Everywhere else the
     original function runs, and `bfa_native.status()` says
     `unsupported-cpu`. Mention this when the kernel uses extensions beyond
     the baseline (an AVX2 kernel leaves CPUs without AVX2 to the original;
     `[native] cpu = "baseline"` keeps ports on every CPU of the
     architecture).
   * `BFA_DISABLE=1` turns every port off.
   * `bfa_native.status()` shows the calls and fallbacks of each kernel.
7. When you or the user edit a ported function, or a constant it reads, it
   runs its own code from then on (`edited since its kernel was verified`).
   That is correct, only slower: scan and `bfa_go` with `port: true` again to
   give the new code a kernel. In C and C++, run the build command after any
   edit of a file with ported functions, so that the other kernels in it are
   used again.
