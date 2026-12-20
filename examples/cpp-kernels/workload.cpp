// The workload: a deterministic batch over the kernels, printing one
// checksum line that must not change.
#include <cstdint>
#include <cstdio>
#include <vector>

#include "kernels.hpp"

namespace {

std::uint64_t state = 0x9E3779B97F4A7C15ull;

double next_unit() {
    state ^= state << 13;
    state ^= state >> 7;
    state ^= state << 17;
    return static_cast<double>(state >> 11) / 9007199254740992.0;
}

}  // namespace

int main() {
    constexpr int N = 4000, ROUNDS = 60;
    std::vector<double> xs(N), ys(N);
    std::vector<std::uint8_t> bytes(N);
    unsigned long long pairs = 0, above = 0, steps = 0;
    std::uint32_t hash = 0;
    double dots = 0.0;
    for (int r = 0; r < ROUNDS; r++) {
        for (int i = 0; i < N; i++) {
            xs[i] = next_unit() * 1000.0;
            ys[i] = next_unit() - 0.5;
            bytes[i] = static_cast<std::uint8_t>(next_unit() * 256.0);
        }
        pairs += kern::close_pairs(xs, 0.05 + r * 0.001);
        above += kern::count_above(xs, 500.0);
        dots += kern::dot(xs, ys);
        hash ^= kern::fnv1a(bytes);
        kern::scale(ys, 1.5);
        dots += kern::dot(ys, ys);
        steps += static_cast<unsigned long long>(kern::collatz_steps(1 + r * 997));
    }
    std::printf("checksum pairs=%llu above=%llu hash=%08x steps=%llu dots=%.17g\n", pairs, above,
                static_cast<unsigned>(hash), steps, dots);
    return 0;
}
