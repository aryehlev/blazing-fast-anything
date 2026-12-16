---
name: verify
description: Check, explain, install or roll back a BlazinglyFastAnything optimization attempt (the bfa MCP tools). Use when asked whether a claimed speedup is real and safe, to review a saved bfa session, or to apply or undo a verified change.
---

# Review, apply or undo

1. Locate the work with `bfa_history` (sessions) and `bfa_status` (attempts
   and their verdicts). Use explicit `session` and `attempt` ids from here on.
2. For an edited workspace that has no verdict yet, or one where `bfa_diff`
   reports `draftChanged: true`, run `bfa_verify` first.
3. Read the evidence with `bfa_context` (`attempt`, `details: true`), or
   `data.evidence` of the verify result:
   * `conclusion`: the decision (`verified`, `rejected` or `inconclusive`),
     its reasons, and the level V0–V5;
   * `checks`: scope, build, native gates, tests, replay, workloads and
     timing. Look for `unclear` or `not run` entries, which limit the claim;
   * replay: captured, held-out, generated and contract cases. For ports,
     check that the calls were native;
   * `planted`: bugs caught out of planted, and how many were likely
     equivalent mutants and were replaced;
   * `timings`: the gain with its 95% interval against the bar
     (`max(control noise, min_gain)`), the number of runs (extended runs mean
     it was close), and peak memory before and after.
4. Read the patch with `bfa_diff`. Look for removed work, changed error
   handling, and behaviour the replay could not see, such as I/O, global
   state, or inputs unlike the captured ones. `bfa_report` writes Markdown,
   JSON and HTML reports.
5. Report the before and after times, the interval, the level, what was not
   compared, and the session and attempt ids.
6. Call `bfa_apply` only when the user has asked for the change to be
   installed. It refuses unverified attempts, and project files that changed
   since the scan. Do not pass `force` without the user's explicit consent.
   `bfa_undo` restores exactly what `bfa_apply` changed. It refuses if those
   files were edited since; again, use `force` only with consent.
