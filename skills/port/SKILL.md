---
name: port
description: Move a measured numeric or byte-processing hot function into a verified native kernel that ships as assembly, with BlazinglyFastAnything (the bfa MCP tools), or judge whether a port is worth it. Use when a bfa scan marks a target as portable or the user asks for a native, C or assembly speedup.
---

# Port a hot function to a native kernel

1. Start from a scan (`bfa:profile`). A target shows `native: true` when its
   types fit the kernel ABI: lists of int or float, bytes, bytearray, and int,
   float or bool scalars. `lowerable: true` means BFA can translate it to C
   exactly. If the time is in I/O or in callees, say so: a port will not
   help.
2. Call `bfa_contract` with the function to see what a kernel must preserve:
   its types, facts with their provenance, and any developer domain.
3. Call `bfa_go` with `port: true` and the `focus`. It runs the lab search
   and packages the winner into `bfa_native/`, then verifies the whole
   patch. The search covers:
   * the exact C lowering, compiled to assembly;
   * compiler flags;
   * assembly-level edits (loop alignment, and swaps of independent
     instructions);
   * the user's candidates;
   * a model, if one is configured.

   Report the verdict, the level (a port needs at least `[native]
   min_level`, V3 by default) and the workload speedup. Also say whether an
   assembly edit won, or whether the compiler's output shipped: the stderr
   log has an `assembly edits:` line.
4. To write or tune a kernel yourself, call `bfa_prepare` with `port: true`
   and the `focus`. In `data.workspace`, the kernel is
   `bfa_native/kernels/<symbol>/kernel.s`, the assembly that is verified and
   shipped. `kernel.c` beside it is its origin.
   * To write assembly, edit `kernel.s`. Keep the global symbol and the C
     calling convention. Assembly that is not the compiler's output for
     `kernel.c` may use any extension of this CPU, so set
     `bfa_native/kernels.json` `target.features` to every extension it may
     use. Verification prints the exact list if it is short.
   * To write C, edit `kernel.c`, then run `python3 bfa_native/build.py
     --regen` in the workspace. This recompiles it to `kernel.s` and
     replaces any assembly edits.

   You may also change the `flags` in `kernels.json`. `glue.c`,
   `bfa_kernel.h`, `cflags` and the target's arch and OS are regenerated or
   checked during verification and must match. Return `BFA_FALLBACK` for
   any input you do not handle exactly. The original Python then runs, so
   overflow, bigints and exceptions stay correct. If the kernel relies on a
   contract fact, declare it in a `bfa:assumes <fact id>` comment
   (`/* ... */` in C, `#` or `//` in assembly). Then call `bfa_verify`.
5. Read the native checks: the guard-page harness, sanitizers, differential
   and edge-case gates, and exhaustive proof for finite domains. Also check
   the replay's native call count, which shows the kernel actually ran.
   Compare with a same-language attempt (`bfa:optimize`) when a simpler fix
   might do as well.
6. Call `bfa_apply` only when asked. It assembles the kernels with
   `python3 bfa_native/build.py`. Tell the user to run that command on each
   machine that runs the code.
   * A kernel runs only on the architecture and OS it was verified on, and
     only on CPUs that have its `target.features`. Everywhere else the
     Python stays, and `bfa_native.status()` says `unsupported-cpu`.
     Mention this when the kernel was built with `-march=native`.
   * `BFA_DISABLE=1` turns every port off.
   * `bfa_native.status()` shows the calls and fallbacks of each kernel.
