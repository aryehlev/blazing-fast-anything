// Representative workload: used for timing and application-level replay
// (its stdout must be identical with native kernels):
//   dotnet build -c Release && dotnet bin/Release/net8.0/csharp-kernels.dll
using BidKernels;

static double Round(double x, int digits)
{
    double p = Math.Pow(10, digits);
    return Math.Round(x * p) / p;
}

var rng = new Random(1234);
long total = 0;
for (int iter = 0; iter < 360; iter++)
{
    var prices = new double[4096];
    for (int i = 0; i < prices.Length; i++)
    {
        prices[i] = Round(rng.NextDouble() * 5, 4);
    }
    double floor = Round(0.5 + rng.NextDouble() * 2, 2);
    for (int r = 0; r < 200; r++)
    {
        total += Kernels.CountEligibleBids(prices, floor + r * 0.01);
    }
    var feats = new double[64];
    var weights = new double[64];
    for (int i = 0; i < feats.Length; i++)
    {
        feats[i] = rng.NextDouble() * 2 - 1;
        weights[i] = rng.NextDouble() * 2 - 1;
    }
    total += (long)(Kernels.Dot(feats, weights) * 1000);
    var ints = new int[256];
    for (int i = 0; i < ints.Length; i++)
    {
        ints[i] = rng.Next(2001) - 1000;
    }
    total += Kernels.SumSquares(ints);
    var key = System.Text.Encoding.UTF8.GetBytes($"user-{rng.Next(1000000)}|slot-{rng.Next(100)}");
    total ^= Kernels.Fnv1a(key);
    for (int r = 0; r < 100; r++)
    {
        Kernels.ScaleInPlace(prices, 1.0001);
    }
    total += Kernels.ClosePairs(prices[..3000], 0.001);
    total += Kernels.CollatzSteps(1 + rng.Next(50000));
    total += (long)(Kernels.Rms(weights) * 1e6);
}
Console.WriteLine($"checksum {total}");
