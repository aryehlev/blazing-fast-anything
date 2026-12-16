---
name: port
description: Move a measured numeric or byte-processing hot function into a verified native C kernel with BlazinglyFastAnything (the bfa MCP tools), or judge whether a port is worth it. Use when a bfa scan marks a target as portable or the user asks for a native/C speedup.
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
   (lowering, compiler flags, the user's candidates, and a model if one is
   configured), packages the winner into `bfa_native/`, and verifies the
   whole patch. Report the verdict, the level (a port needs at least
   `[native] min_level`, V3 by default) and the workload speedup.
4. To write or tune a kernel yourself, call `bfa_prepare` with `port: true`
   and the `focus`. In `data.workspace`, edit only
   `bfa_native/kernels/<symbol>/kernel.c`, and optionally the `flags` in
   `bfa_native/kernels.json`. `glue.c`, `bfa_kernel.h` and `cflags` are
   regenerated during verification and must match. Return `BFA_FALLBACK`
   for any input you do not handle exactly. The original Python then runs,
   so overflow, bigints and exceptions stay correct. If the kernel relies on
   a contract fact, declare it in a `/* bfa:assumes <fact id> */` comment.
   Then call `bfa_verify`.
5. Read the native checks: the guard-page harness, sanitizers, differential
   and edge-case gates, and exhaustive proof for finite domains. Also check
   the replay's native call count, which shows the kernel actually ran.
   Compare with a same-language attempt (`bfa:optimize`) when a simpler fix
   might do as well.
6. Call `bfa_apply` only when asked. It builds the kernels with
   `python3 bfa_native/build.py`. Tell the user to run that command again
   on each machine that runs the code. `BFA_DISABLE=1` turns every port
   off, and `bfa_native.status()` shows the calls and fallbacks of each
   kernel.
