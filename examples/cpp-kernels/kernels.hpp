// Hot loops of a small numeric program, in C++20.
#pragma once

#include <cstddef>
#include <cstdint>
#include <span>
#include <vector>

namespace kern {

std::size_t count_above(std::span<const double> xs, double threshold);
double dot(const std::vector<double> &xs, const std::vector<double> &ys);
std::uint32_t fnv1a(std::span<const std::uint8_t> data);
void scale(std::span<double> xs, double factor);
std::size_t close_pairs(const std::vector<double> &xs, double eps);
int collatz_steps(long n);

}  // namespace kern
