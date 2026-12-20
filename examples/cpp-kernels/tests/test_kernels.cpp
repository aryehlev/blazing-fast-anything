// Unit tests for the kernels: prints "ok" or fails.
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <vector>

#include "kernels.hpp"

#define CHECK(cond)                                                          \
    do {                                                                     \
        if (!(cond)) {                                                       \
            std::fprintf(stderr, "%s:%d: CHECK(%s) failed\n", __FILE__, __LINE__, #cond); \
            std::exit(1);                                                    \
        }                                                                    \
    } while (0)

int main() {
    std::vector<double> xs = {0.5, 3.0, -1.0, 7.25, 3.0};
    CHECK(kern::count_above(xs, 2.0) == 3);
    CHECK(kern::count_above(std::span<const double>(), 0.0) == 0);

    std::vector<double> a = {1.0, 2.0, 3.0}, b = {4.0, -5.0, 6.0};
    CHECK(kern::dot(a, b) == 12.0);

    const std::uint8_t text[] = {'a', 'b', 'c'};
    CHECK(kern::fnv1a(text) == 0x1a47e90bu);
    CHECK(kern::fnv1a(std::span<const std::uint8_t>()) == 2166136261u);

    std::vector<double> s = {1.0, -2.0, 0.25};
    kern::scale(s, 4.0);
    CHECK(s[0] == 4.0 && s[1] == -8.0 && s[2] == 1.0);

    std::vector<double> big(400);
    for (int i = 0; i < 400; i++) big[i] = i * 0.001;
    CHECK(kern::close_pairs(big, 0.0015) == 399);
    CHECK(kern::close_pairs(big, -1.0) == 0);
    CHECK(kern::close_pairs({}, 1.0) == 0);

    CHECK(kern::collatz_steps(1) == 0);
    CHECK(kern::collatz_steps(27) == 111);
    CHECK(kern::collatz_steps(100000) == 128);
    std::puts("ok");
    return 0;
}
