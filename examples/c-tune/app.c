/* Mode A example: an unchanged C program whose speed depends on how it is
 * built. `bfa tune` tries compiler-flag variants, keeps only those that pass
 * `--check`, and ranks them with interleaved, statistically tested runs. */
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

#define N (1 << 20)
static uint64_t data[N];

static uint64_t kernel(void) {
    uint64_t bits = 0;
    for (int r = 0; r < 40; r++)
        for (size_t i = 0; i < N; i++) bits += (uint64_t)__builtin_popcountll(data[i] ^ (uint64_t)r);
    return bits;
}

int main(int argc, char** argv) {
    uint64_t x = 0x9E3779B97F4A7C15ull;
    for (size_t i = 0; i < N; i++) {
        x ^= x << 13; x ^= x >> 7; x ^= x << 17;
        data[i] = x;
    }
    struct timespec t0, t1;
    clock_gettime(CLOCK_MONOTONIC, &t0);
    uint64_t r = kernel();
    clock_gettime(CLOCK_MONOTONIC, &t1);
    if (argc > 1 && strcmp(argv[1], "--check") == 0) {
        if (r != 1342280792ull) { fprintf(stderr, "wrong result %llu\n", (unsigned long long)r); return 1; }
        puts("ok");
        return 0;
    }
    printf("result %llu\n", (unsigned long long)r);
    printf("bfa-metric: %.6f\n", (double)(t1.tv_sec - t0.tv_sec) + (double)(t1.tv_nsec - t0.tv_nsec) * 1e-9);
    return 0;
}
