"""Representative workload: used for profiling, real-input capture and
application-level replay (its stdout must be identical with native kernels)."""

import random

import kernels


def main():
    rng = random.Random(1234)
    total = 0
    for _ in range(200):
        prices = [round(rng.uniform(0.0, 5.0), 4) for _ in range(512)]
        floor = round(rng.uniform(0.5, 2.5), 2)
        total += kernels.count_eligible_bids(prices, floor)
        feats = [rng.uniform(-1.0, 1.0) for _ in range(64)]
        weights = [rng.uniform(-1.0, 1.0) for _ in range(64)]
        total += int(kernels.dot(feats, weights) * 1000)
        total += kernels.sum_squares([rng.randint(-1000, 1000) for _ in range(256)])
        key = f"user-{rng.randint(0, 10**6)}|slot-{rng.randint(0, 99)}".encode()
        total ^= kernels.fnv1a32(key)
        kernels.scale_in_place(prices, 1.05)
        total += kernels.close_pairs(prices[:160], 0.001)
        total += kernels.collatz_steps(rng.randint(1, 50000))
        total += int(kernels.rms(weights) * 1e6)
    print("checksum", total)


if __name__ == "__main__":
    main()
