package demo;

import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.SplittableRandom;

/**
 * Representative workload: used for profiling, real-input capture and
 * application-level replay (its stdout must be identical with native kernels).
 */
public final class Workload {
    private Workload() {
    }

    public static void main(String[] args) {
        SplittableRandom rng = new SplittableRandom(1234);
        long total = 0;
        for (int round = 0; round < 1500; round++) {
            double[] prices = new double[4096];
            for (int i = 0; i < prices.length; i++) {
                prices[i] = Math.round(rng.nextDouble() * 5.0 * 10000.0) / 10000.0;
            }
            double floor = Math.round((0.5 + rng.nextDouble() * 2.0) * 100.0) / 100.0;
            total += Kernels.countEligibleBids(prices, floor);
            double[] feats = new double[64];
            double[] weights = new double[64];
            for (int i = 0; i < 64; i++) {
                feats[i] = rng.nextDouble() * 2.0 - 1.0;
                weights[i] = rng.nextDouble() * 2.0 - 1.0;
            }
            total += (long) (Kernels.dot(feats, weights) * 1000.0);
            int[] xs = new int[256];
            for (int i = 0; i < xs.length; i++) {
                xs[i] = rng.nextInt(-1000, 1001);
            }
            total += Kernels.sumSquares(xs);
            byte[] key = ("user-" + rng.nextInt(1_000_000) + "|slot-" + rng.nextInt(100))
                    .getBytes(StandardCharsets.UTF_8);
            total ^= Kernels.fnv1a32(key);
            Kernels.scaleInPlace(prices, 1.05);
            total += Kernels.closePairs(Arrays.copyOf(prices, 2000), 0.001);
            total += Kernels.collatzSteps(rng.nextInt(1, 50_001));
            total += (long) (Kernels.rms(weights) * 1e6);
        }
        System.out.println("checksum " + total);
    }
}
