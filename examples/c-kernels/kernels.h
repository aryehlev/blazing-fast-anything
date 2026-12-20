#ifndef KERNELS_H
#define KERNELS_H

#include <stddef.h>
#include <stdint.h>

size_t count_above(const double *xs, size_t n, double threshold);
double dot(const double *xs, const double *ys, size_t n);
uint32_t fnv1a(const unsigned char *data, size_t n);
void scale(double *xs, size_t n, double factor);
size_t close_pairs(const double *xs, size_t n, double eps);
int collatz_steps(long n);

#endif
