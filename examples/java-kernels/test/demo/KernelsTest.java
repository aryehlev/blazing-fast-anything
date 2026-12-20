package demo;

import java.nio.charset.StandardCharsets;
import java.util.Arrays;

/** Plain checks (no test framework): prints "ok" or exits with status 1. */
public final class KernelsTest {
    private static int failures;

    private KernelsTest() {
    }

    static void check(boolean ok, String what) {
        if (!ok) {
            System.out.println("FAIL " + what);
            failures++;
        }
    }

    static void throwsOf(Class<? extends Throwable> want, Runnable r, String what) {
        try {
            r.run();
            check(false, what + ": no exception");
        } catch (Throwable e) {
            check(want.isInstance(e), what + ": " + e);
        }
    }

    public static void main(String[] args) {
        check(Kernels.countEligibleBids(new double[]{1.0, 2.5, 3.0, Double.NaN, 2.49}, 2.5) == 2, "count");
        check(Kernels.countEligibleBids(new double[0], 0.0) == 0, "count empty");
        check(Kernels.dot(new double[]{1, 2, 3}, new double[]{4, 5, 6}) == 32.0, "dot");
        check(Double.doubleToRawLongBits(Kernels.dot(new double[]{-1.0}, new double[]{0.0})) == 0L,
              "dot: 0.0 + -0.0 is +0.0");
        check(Kernels.fnv1a32(new byte[0]) == 0x811C9DC5, "fnv empty");
        check(Kernels.fnv1a32("a".getBytes(StandardCharsets.UTF_8)) == 0xE40C292C, "fnv a");
        check(Kernels.fnv1a32(new byte[]{(byte) 0xFF, (byte) 0x80}) == Kernels.fnv1a32(new byte[]{-1, -128}),
              "fnv high bytes");
        check(Kernels.sumSquares(new int[]{3, -4, Integer.MIN_VALUE}) == 25L + 4611686018427387904L, "sumSquares");
        double[] xs = {1.0, -2.0, 0.5};
        Kernels.scaleInPlace(xs, 2.0);
        check(Arrays.equals(xs, new double[]{2.0, -4.0, 1.0}), "scale");
        check(Kernels.closePairs(new double[]{1.0, 1.0005, 2.0, 1.0002}, 0.001) == 3, "closePairs");
        check(Kernels.collatzSteps(1) == 0 && Kernels.collatzSteps(27) == 111, "collatz");
        check(Kernels.collatzSteps(100_000) == 128, "collatz outside the declared domain");
        check(Kernels.rms(new double[0]) == 0.0, "rms empty");
        check(Kernels.rms(new double[]{3.0, 4.0}) == Math.sqrt(12.5), "rms");
        // Java's own exceptions: the native kernels fall back to the Java code for these
        throwsOf(ArrayIndexOutOfBoundsException.class, () -> Kernels.dot(new double[]{1, 2}, new double[]{1}),
                 "dot length mismatch");
        throwsOf(NullPointerException.class, () -> Kernels.countEligibleBids(null, 1.0), "count null");
        throwsOf(NullPointerException.class, () -> Kernels.scaleInPlace(null, 1.0), "scale null");
        if (failures > 0) {
            System.exit(1);
        }
        System.out.println("ok");
    }
}
