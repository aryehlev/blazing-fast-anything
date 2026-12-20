/* Unit tests: make test (prints "ok", exits non-zero on a failure). */
#include <math.h>
#include <stdio.h>

#include "kernels.h"

static int failures = 0;

#define CHECK(cond)                                                     \
    do {                                                                \
        if (!(cond)) {                                                  \
            printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);      \
            failures++;                                                 \
        }                                                               \
    } while (0)

int main(void) {
    double xs[6] = {0.5, 2.0, -1.0, 3.5, 2.0, 0.0};
    double ys[6] = {1.0, 1.0, 1.0, 1.0, 1.0, 1.0};
    unsigned char text[3] = {'a', 'b', 'c'};
    double big[400];
    for (int i = 0; i < 400; i++) {
        big[i] = i * 0.001;
    }
    CHECK(count_above(xs, 6, 1.0) == 3);
    CHECK(count_above(xs, 0, 1.0) == 0);
    CHECK(count_above(xs, 6, NAN) == 0);
    CHECK(dot(xs, ys, 6) == 7.0);
    CHECK(fnv1a(text, 0) == 2166136261u);
    CHECK(fnv1a(text, 3) == 0x1a47e90bu);
    CHECK(close_pairs(xs, 6, 0.1) == 1);
    CHECK(close_pairs(big, 400, 0.0015) == 399);
    CHECK(close_pairs(big, 400, -1.0) == 0);
    CHECK(collatz_steps(1) == 0);
    CHECK(collatz_steps(27) == 111);
    CHECK(collatz_steps(100000) == 128);
    scale(xs, 6, 2.0);
    CHECK(xs[0] == 1.0 && xs[3] == 7.0 && signbit(xs[5]) == 0);
    if (failures) {
        return 1;
    }
    printf("ok\n");
    return 0;
}
