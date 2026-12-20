/* The workload: a deterministic batch over the kernels, printing one
   checksum line that must not change. */
#include <stdio.h>
#include <stdlib.h>

#include "kernels.h"

static unsigned long long state = 0x9E3779B97F4A7C15ull;

static double next_unit(void) {
    state ^= state << 13;
    state ^= state >> 7;
    state ^= state << 17;
    return (double)(state >> 11) / 9007199254740992.0;
}

int main(void) {
    enum { N = 4000, ROUNDS = 60 };
    double *xs = malloc(N * sizeof(double));
    double *ys = malloc(N * sizeof(double));
    unsigned char *bytes = malloc(N);
    unsigned long long pairs = 0, above = 0, steps = 0;
    unsigned int hash = 0;
    double dots = 0.0;
    for (int r = 0; r < ROUNDS; r++) {
        for (int i = 0; i < N; i++) {
            xs[i] = next_unit() * 1000.0;
            ys[i] = next_unit() - 0.5;
            bytes[i] = (unsigned char)(next_unit() * 256.0);
        }
        pairs += close_pairs(xs, N, 0.05 + r * 0.001);
        above += count_above(xs, N, 500.0);
        dots += dot(xs, ys, N);
        hash ^= fnv1a(bytes, N);
        scale(ys, N, 1.5);
        dots += dot(ys, ys, N);
        steps += (unsigned long long)collatz_steps(1 + r * 997);
    }
    printf("checksum pairs=%llu above=%llu hash=%08x steps=%llu dots=%.17g\n", pairs, above, hash, steps, dots);
    free(xs);
    free(ys);
    free(bytes);
    return 0;
}
