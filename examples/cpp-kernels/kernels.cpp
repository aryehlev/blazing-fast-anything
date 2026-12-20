// Hot loops of a small numeric program, in C++20.
#include <cmath>

#include "kernels.hpp"

namespace kern {

// How many values exceed the threshold (a float count over a span).
std::size_t count_above(std::span<const double> xs, double threshold) {
    std::size_t count = 0;
    for (double x : xs) {
        if (x > threshold) {
            ++count;
        }
    }
    return count;
}

// Dot product, summed left to right (ys must be at least as long as xs).
double dot(const std::vector<double> &xs, const std::vector<double> &ys) {
    double total = 0.0;
    for (std::size_t i = 0; i < xs.size(); ++i) {
        total += xs[i] * ys[i];
    }
    return total;
}

// 32-bit FNV-1a hash of a byte buffer (unsigned arithmetic wraps).
std::uint32_t fnv1a(std::span<const std::uint8_t> data) {
    std::uint32_t h = 2166136261u;
    for (std::size_t i = 0; i < data.size(); ++i) {
        h ^= data[i];
        h *= 16777619u;
    }
    return h;
}

// Multiply every element by a factor, in place.
void scale(std::span<double> xs, double factor) {
    for (std::size_t i = 0; i < xs.size(); ++i) {
        xs[i] *= factor;
    }
}

// Pairs (i < j) of values closer than eps: a nested loop.
std::size_t close_pairs(const std::vector<double> &xs, double eps) {
    std::size_t pairs = 0;
    for (std::size_t i = 0; i < xs.size(); ++i) {
        for (std::size_t j = i + 1; j < xs.size(); ++j) {
            if (std::abs(xs[i] - xs[j]) < eps) {
                ++pairs;
            }
        }
    }
    return pairs;
}

// Steps of the Collatz map from n down to 1 (only defined for n >= 1:
// bfa.toml restricts the domain).
int collatz_steps(long n) {
    int steps = 0;
    while (n != 1) {
        if (n % 2 == 0) {
            n = n / 2;
        } else {
            n = 3 * n + 1;
        }
        ++steps;
    }
    return steps;
}

}  // namespace kern
