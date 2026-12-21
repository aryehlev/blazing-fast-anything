// The hot paths of an (illustrative) real-time bidding service:
// examples/go-kernels in C#. BFA reads the types from the C# compiler.
namespace BidKernels;

public static class Kernels
{
    const uint FnvOffset = 2166136261;
    const uint FnvPrime = 16777619;

    /// Counts the prices at or above the floor.
    public static int CountEligibleBids(double[] prices, double floor)
    {
        int n = 0;
        foreach (double p in prices)
        {
            if (p >= floor)
            {
                n++;
            }
        }
        return n;
    }

    /// The dot product of a and b (b at least as long as a).
    public static double Dot(double[] a, double[] b)
    {
        double s = 0;
        for (int i = 0; i < a.Length; i++)
        {
            s += a[i] * b[i];
        }
        return s;
    }

    /// Adds the squares of xs; int arithmetic wraps around.
    public static int SumSquares(int[] xs)
    {
        int s = 0;
        foreach (int x in xs)
        {
            s += x * x;
        }
        return s;
    }

    /// FNV-1a (32-bit) over the bytes of a key.
    public static uint Fnv1a(byte[] key)
    {
        uint h = FnvOffset;
        for (int i = 0; i < key.Length; i++)
        {
            h ^= key[i];
            h *= FnvPrime;
        }
        return h;
    }

    /// Multiplies every element of xs by k.
    public static void ScaleInPlace(double[] xs, double k)
    {
        for (int i = 0; i < xs.Length; i++)
        {
            xs[i] *= k;
        }
    }

    /// Counts the pairs of xs closer than eps.
    public static int ClosePairs(double[] xs, double eps)
    {
        int n = 0;
        for (int i = 0; i < xs.Length; i++)
        {
            for (int j = i + 1; j < xs.Length; j++)
            {
                if (Math.Abs(xs[i] - xs[j]) < eps)
                {
                    n++;
                }
            }
        }
        return n;
    }

    /// Never terminates for n <= 0: bfa.toml restricts the domain.
    public static int CollatzSteps(long n)
    {
        int steps = 0;
        while (n != 1)
        {
            if (n % 2 == 0)
            {
                n /= 2;
            }
            else
            {
                n = 3 * n + 1;
            }
            steps++;
        }
        return steps;
    }

    /// The root mean square of xs (0 for none).
    public static double Rms(double[] xs)
    {
        if (xs.Length == 0)
        {
            return 0;
        }
        double s = 0;
        foreach (double x in xs)
        {
            s += x * x;
        }
        return Math.Sqrt(s / xs.Length);
    }
}
