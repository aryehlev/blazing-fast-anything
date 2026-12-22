---
name: optimize
description: Make a measured hot function faster in its own language with BlazinglyFastAnything (the bfa MCP tools), then prove it. Use for algorithmic fixes, caching, batching or data-structure changes on a function a bfa scan found.
---

# Optimize in the same language

1. Find the session with `bfa_history` and `bfa_status`, or run the
   `bfa:profile` steps first. Work on a function from the scan's targets,
   or without targets on one of `data.hottest`.
2. If the scan names a built-in edit for the function (`recipe`), try it
   first: `bfa_go` with `same: true` and the `focus`. It is verified
   automatically. If it is verified, skip to step 6. For a function that
   cannot be replayed (a method, the entry script), verification runs the
   workload with bugs planted in it, in a throwaway checkout: make sure that
   wrong results cannot reach a real service or shared data.
3. For your own change, call `bfa_prepare` with the session and `focus`, plus
   any other measured functions you must also change. Read the file named
   by `data.brief` (`BRIEF.md`). It has the source, sample real calls, the
   rules and the checks that will run. Held-out calls are deliberately left
   out.
4. Edit **only inside `data.workspace`**, and only the focus functions. You
   may add private helpers. Module-level changes, tests, workloads and
   `bfa.toml` are out of scope. Never edit the user's project directly.
   Preserve return values, exception types, argument mutation, ordering,
   object identity where callers rely on it, and printed output. Check
   whether a cache could go stale or keep memory alive. Keep unrelated
   ideas in separate attempts.
5. Call `bfa_verify` with the session and attempt.
   * `rejected`: read the reasons (the first failed check comes first). Fix
     the same workspace, then verify again.
   * `inconclusive`: say why. Timing too close to the bar? Retry once with
     more `runs`, or report it. A planted bug the replay could not catch
     means the evidence is thin; do not work around it.
   * `verified`: continue.

   Never weaken a check to get a pass (exclusions, thresholds, tests).
6. Review with `bfa_diff` (`draftChanged: true` means the workspace has
   edits that were not verified) and `bfa_context` with the attempt. Report
   the speedup with its confidence interval, the bar, the level and the
   replay and planted-bug counts.
7. Call `bfa_apply` only when the user asks to install the change. Tell them
   that `bfa_undo` reverses it.
