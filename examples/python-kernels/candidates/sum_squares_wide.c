/* Hand-written candidate for kernels.sum_squares.
 *
 * The lowering checks for int64 overflow after every multiply and add, which
 * keeps the loop scalar. This version is exact without per-element branches:
 *
 *  - Any |x| >= 2^32 makes x*x >= 2^64, so the exact result cannot fit in
 *    int64 and we must fall back anyway: OR the high halves together and
 *    check once at the end.
 *  - Otherwise x*x fits in 64 unsigned bits. Accumulate its low and high
 *    32-bit halves separately; with fewer than 2^32 elements neither sum can
 *    wrap. Recombine in 128 bits and fall back if the total exceeds INT64_MAX
 *    (all terms are non-negative, so no intermediate can matter).
 *
 * The loop is branch-free and vectorizes (32x32->64 multiplies).
 * No assumptions beyond language semantics, so nothing is declared.
 */
#include <stdint.h>
#include <stddef.h>

int32_t bfa_kernels_sum_squares(const int64_t* xs, size_t xs_len, int64_t* out) {
    if (xs_len >= ((size_t)1 << 32)) return BFA_FALLBACK;
    uint64_t big = 0, lo = 0, hi = 0;
    for (size_t i = 0; i < xs_len; i++) {
        uint64_t x = (uint64_t)xs[i];
        uint64_t sign = (uint64_t)((int64_t)x >> 63);
        uint64_t a = (x ^ sign) - sign;          /* |x|, also correct for INT64_MIN */
        big |= a >> 32;
        uint64_t sq = (uint64_t)(uint32_t)a * (uint32_t)a;
        lo += sq & 0xffffffffu;
        hi += sq >> 32;
    }
    if (big) return BFA_FALLBACK;
    unsigned __int128 total = ((unsigned __int128)hi << 32) + lo;
    if (total > (unsigned __int128)INT64_MAX) return BFA_FALLBACK;
    *out = (int64_t)total;
    return BFA_OK;
}
