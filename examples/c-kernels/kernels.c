/* Hot loops of a small numeric program, in plain C. */
#include <math.h>

#include "kernels.h"

/* How many values exceed the threshold (a float count over an array). */
size_t count_above(const double *xs, size_t n, double threshold) {
    size_t count = 0;
    for (size_t i = 0; i < n; i++) {
        if (xs[i] > threshold) {
            count++;
        }
    }
    return count;
}

/* Dot product, summed left to right. */
double dot(const double *xs, const double *ys, size_t n) {
    double total = 0.0;
    for (size_t i = 0; i < n; i++) {
        total += xs[i] * ys[i];
    }
    return total;
}

/* 32-bit FNV-1a hash of a byte buffer (unsigned arithmetic wraps). */
uint32_t fnv1a(const unsigned char *data, size_t n) {
    uint32_t h = 2166136261u;
    for (size_t i = 0; i < n; i++) {
        h ^= data[i];
        h *= 16777619u;
    }
    return h;
}

/* Multiply every element by a factor, in place. */
void scale(double *xs, size_t n, double factor) {
    for (size_t i = 0; i < n; i++) {
        xs[i] *= factor;
    }
}

/* Pairs (i < j) of values closer than eps: a nested loop. */
size_t close_pairs(const double *xs, size_t n, double eps) {
    size_t pairs = 0;
    for (size_t i = 0; i < n; i++) {
        for (size_t j = i + 1; j < n; j++) {
            if (fabs(xs[i] - xs[j]) < eps) {
                pairs++;
            }
        }
    }
    return pairs;
}

/* Steps of the Collatz map from n down to 1 (only defined for n >= 1:
   bfa.toml restricts the domain). */
int collatz_steps(long n) {
    int steps = 0;
    while (n != 1) {
        if (n % 2 == 0) {
            n = n / 2;
        } else {
            n = 3 * n + 1;
        }
        steps++;
    }
    return steps;
}
