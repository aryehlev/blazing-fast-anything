// The project's tests: `dotnet run --project test -c Release` prints "ok".
using BidKernels;

int failures = 0;
void Check(string name, object got, object want)
{
    if (!Equals(got, want))
    {
        Console.Error.WriteLine($"{name}: got {got}, want {want}");
        failures++;
    }
}

Check("count", Kernels.CountEligibleBids(new double[] { 1, 2.5, 0.5, 3 }, 1), 3);
Check("count empty", Kernels.CountEligibleBids(new double[0], 1), 0);
Check("dot", Kernels.Dot(new double[] { 1, 2, 3 }, new double[] { 4, 5, 6 }), 32.0);
Check("sum squares", Kernels.SumSquares(new[] { 1, -2, 3 }), 14);
Check("sum squares wraps", Kernels.SumSquares(new[] { 46341, 46341 }), 9266); // 2 * 46341^2 wraps at 32 bits
Check("fnv", Kernels.Fnv1a(System.Text.Encoding.ASCII.GetBytes("abc")), 0x1A47E90Bu);
var xs = new double[] { 1, 2 };
Kernels.ScaleInPlace(xs, 2);
Check("scale", xs[0] == 2 && xs[1] == 4, true);
Check("close", Kernels.ClosePairs(new double[] { 1, 1.0005, 3 }, 0.001), 1);
Check("close nan", Kernels.ClosePairs(new double[] { double.NaN, 1, 1 }, 0.5), 1);
Check("collatz", Kernels.CollatzSteps(27), 111);
Check("rms", Kernels.Rms(new double[] { 3, 4 }), Math.Sqrt(12.5));
Check("rms empty", Kernels.Rms(new double[0]), 0.0);
try
{
    Kernels.Dot(new double[] { 1, 2 }, new double[] { 1 });
    Console.Error.WriteLine("Dot with a short b must throw");
    failures++;
}
catch (IndexOutOfRangeException)
{
}
Console.WriteLine(failures == 0 ? "ok" : $"{failures} failed");
return failures == 0 ? 0 : 1;
