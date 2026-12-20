package kernels

import (
	"math"
	"testing"
)

func TestKernels(t *testing.T) {
	check := func(name string, got, want interface{}) {
		t.Helper()
		if got != want {
			t.Errorf("%s: got %v, want %v", name, got, want)
		}
	}
	check("count", CountEligibleBids([]float64{1, 2.5, 0.5, 3}, 1), 3)
	check("count empty", CountEligibleBids(nil, 1), 0)
	check("dot", Dot([]float64{1, 2, 3}, []float64{4, 5, 6}), 32.0)
	check("sum squares", SumSquares([]int{1, -2, 3}), 14)
	check("sum squares wraps", SumSquares([]int{3037000500, 3037000500}), 290948384) // 2*3037000500*3037000500 wraps
	check("fnv", Hash64([]byte("abc")), int64(-1792535898324117685))
	xs := []float64{1, 2}
	ScaleInPlace(xs, 2)
	check("scale", xs[0] == 2 && xs[1] == 4, true)
	check("close", ClosePairs([]float64{1, 1.0005, 3}, 0.001), 1)
	check("close nan", ClosePairs([]float64{math.NaN(), 1, 1}, 0.5), 1)
	check("collatz", CollatzSteps(27), 111)
	check("rms", RMS([]float64{3, 4}), math.Sqrt(12.5))
	check("rms empty", RMS(nil), 0.0)
	defer func() {
		if recover() == nil {
			t.Errorf("Dot with a short b must panic")
		}
	}()
	Dot([]float64{1, 2}, []float64{1})
}
