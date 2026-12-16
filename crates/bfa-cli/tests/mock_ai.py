"""Scripted stand-in for an AI provider (`[ai] provider = "command"`).

Reads the prompt on stdin, saves it, and answers with a canned candidate for
kernels.sum_squares: first a wrong one, then one that cites an assumption the
contract does not contain, then a correct one. Used by the e2e test to check
that BFA rejects bad AI output and feeds the failures back into the prompt.
"""
import os
import sys

state = sys.argv[1]
os.makedirs(state, exist_ok=True)
prompt = sys.stdin.read()
n = len([f for f in os.listdir(state) if f.startswith("prompt-")]) + 1
with open(os.path.join(state, f"prompt-{n}.txt"), "w") as fh:
    fh.write(prompt)

if "kernels.sum_squares" not in prompt:
    print("Sorry, I only know sum_squares.")
    sys.exit(0)

WRAPPING = r"""
#include "bfa_kernel.h"
int32_t bfa_kernels_sum_squares(const int64_t* xs, size_t xs_len, int64_t* out) {
    uint64_t acc = 0;  /* BUG: wraps instead of falling back */
    for (size_t i = 0; i < xs_len; i++) acc += (uint64_t)xs[i] * (uint64_t)xs[i];
    *out = (int64_t)acc;
    return BFA_OK;
}
"""

CORRECT = r"""
#include "bfa_kernel.h"
int32_t bfa_kernels_sum_squares(const int64_t* xs, size_t xs_len, int64_t* out) {
    if (xs_len >= ((size_t)1 << 32)) return BFA_FALLBACK;
    uint64_t big = 0, lo = 0, hi = 0;
    for (size_t i = 0; i < xs_len; i++) {
        uint64_t x = (uint64_t)xs[i];
        uint64_t s = (uint64_t)((int64_t)x >> 63);
        uint64_t a = (x ^ s) - s;
        big |= a >> 32;
        uint64_t sq = (uint64_t)(uint32_t)a * (uint32_t)a;
        lo += sq & 0xffffffffu;
        hi += sq >> 32;
    }
    if (big) return BFA_FALLBACK;
    unsigned __int128 t = ((unsigned __int128)hi << 32) + lo;
    if (t > (unsigned __int128)INT64_MAX) return BFA_FALLBACK;
    *out = (int64_t)t;
    return BFA_OK;
}
"""

answers = [
    (WRAPPING, "[]", "plain loop"),
    (CORRECT, '["inferred.inputs_small"]', "assumes small inputs"),
    (CORRECT, "[]", "split 32-bit halves, branch-free"),
]
src, assumptions, why = answers[min(n, len(answers)) - 1]
print(f"Here is a candidate.\n```c\n{src}\n```\n```json\n{{\"assumptions\": {assumptions}, \"rationale\": \"{why}\"}}\n```")
