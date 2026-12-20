package demo;

/**
 * Hot paths of an (illustrative) real-time bidding service. Types come from
 * Java itself: BFA reads them with javac.
 */
public final class Kernels {
    static final int FNV_PRIME = 16777619;
    static final int FNV_OFFSET = 0x811C9DC5;

    private Kernels() {
    }

    /** Bids at or above the floor price. */
    public static int countEligibleBids(double[] prices, double floor) {
        int n = 0;
        for (double p : prices) {
            if (p >= floor) {
                n++;
            }
        }
        return n;
    }

    public static double dot(double[] a, double[] b) {
        double s = 0.0;
        for (int i = 0; i < a.length; i++) {
            s += a[i] * b[i];
        }
        return s;
    }

    /** 32-bit FNV-1a over the key's bytes (Java's int arithmetic wraps). */
    public static int fnv1a32(byte[] key) {
        int h = FNV_OFFSET;
        for (byte b : key) {
            h = (h ^ (b & 0xFF)) * FNV_PRIME;
        }
        return h;
    }

    public static long sumSquares(int[] xs) {
        long s = 0;
        for (int x : xs) {
            s += (long) x * x;
        }
        return s;
    }

    public static void scaleInPlace(double[] xs, double k) {
        for (int i = 0; i < xs.length; i++) {
            xs[i] = xs[i] * k;
        }
    }

    /** Pairs of prices closer than eps (a nested loop). */
    public static int closePairs(double[] xs, double eps) {
        int n = 0;
        for (int i = 0; i < xs.length; i++) {
            for (int j = i + 1; j < xs.length; j++) {
                if (Math.abs(xs[i] - xs[j]) < eps) {
                    n++;
                }
            }
        }
        return n;
    }

    /** Never terminates for n <= 0: bfa.toml restricts the domain. */
    public static int collatzSteps(long n) {
        int steps = 0;
        while (n != 1) {
            n = (n % 2 == 0) ? n / 2 : 3 * n + 1;
            steps++;
        }
        return steps;
    }

    public static double rms(double[] xs) {
        if (xs.length == 0) {
            return 0.0;
        }
        double s = 0.0;
        for (double x : xs) {
            s += x * x;
        }
        return Math.sqrt(s / xs.length);
    }
}
