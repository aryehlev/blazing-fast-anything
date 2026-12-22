---
name: profile
description: Find where a project's time goes with BlazinglyFastAnything (the bfa MCP tools). Runs the real workload, profiles it, ranks hot functions and captures their calls. Use when asked why a program is slow, where its bottleneck is, or what to optimize first.
---

# Find the bottleneck

1. Call `bfa_inspect`. It reads `bfa.toml` and runs nothing. If the outcome
   is `needs-input`, the project has no usable workload. Ask the user for a
   command that finishes and prints the same output on every run. Then, with
   their agreement, call `bfa_init` and set `[[workload]] run` (and
   `[checks] test` if they have tests) in `bfa.toml`. Call `bfa_doctor` when
   a tool or compiler seems to be missing.
2. Call `bfa_scan`. **It runs the project's workloads**, so make sure they
   are safe to run repeatedly; a workload that writes to real services or
   data should use disposable data. Pass `quick: true` for a first look
   without call capture.
3. Read the result before anything else:
   * `outcome` and `summary`, then `data.baselines`: time and peak memory
     per workload;
   * `data.targets`: `share` (self time), `total_share` (with callees),
     calls, captured and held-out replay cases, the built-in edit that fits
     (`recipe`), and whether a native port is possible (`native`,
     `lowerable`; `native_reason` says why not);
   * without any target, `data.hottest`: the functions that take the most
     time, for which BFA has no port and no built-in edit. Such a function
     can still be edited by hand (`bfa_prepare`);
   * `data.notes`: anything that limits the evidence, such as a workload
     that BFA cannot profile (timing and output checks only).
4. Save the session id. Call `bfa_context` with `focus` to read a function's
   source and sample calls. A large `total_share` with a small `share` means
   the time is in callees. "est. max" is an Amdahl estimate from the
   profiler and can be wrong in both directions.
5. Call `bfa_plan` to see the strategies BFA can try for each function.

Report the baseline, the measured hot spot, and why it costs time, with
numbers from the scan. Then name the next experiment. If the user asked
only for a diagnosis, stop there. To optimize, continue with the
`bfa:optimize` skill (same language) or the `bfa:port` skill (native
kernel).

Every result lists `actions`: next steps with a tool and structured
arguments. Pass those arguments as given rather than rebuilding them from
the text, and check that the action matches what the user asked for. Only
`bfa_apply` and `bfa_undo` change the user's files.
