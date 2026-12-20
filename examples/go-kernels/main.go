// Representative workload: used for timing and application-level replay
// (its stdout must be identical with native kernels): `go run .`
package main

import (
	"fmt"
	"math"
	"math/rand"

	"example.com/gokernels/kernels"
)

func round(x float64, digits int) float64 {
	p := math.Pow(10, float64(digits))
	return math.Round(x*p) / p
}

func main() {
	rng := rand.New(rand.NewSource(1234))
	total := int64(0)
	for iter := 0; iter < 360; iter++ {
		prices := make([]float64, 4096)
		for i := range prices {
			prices[i] = round(rng.Float64()*5, 4)
		}
		floor := round(0.5+rng.Float64()*2, 2)
		for r := 0; r < 200; r++ {
			total += int64(kernels.CountEligibleBids(prices, floor+float64(r)*0.01))
		}
		feats := make([]float64, 64)
		weights := make([]float64, 64)
		for i := range feats {
			feats[i] = rng.Float64()*2 - 1
			weights[i] = rng.Float64()*2 - 1
		}
		total += int64(kernels.Dot(feats, weights) * 1000)
		ints := make([]int, 256)
		for i := range ints {
			ints[i] = rng.Intn(2001) - 1000
		}
		total += int64(kernels.SumSquares(ints))
		key := fmt.Sprintf("user-%d|slot-%d", rng.Intn(1000000), rng.Intn(100))
		total ^= kernels.Hash64([]byte(key))
		for r := 0; r < 100; r++ {
			kernels.ScaleInPlace(prices, 1.0001)
		}
		total += int64(kernels.ClosePairs(prices[:3000], 0.001))
		total += int64(kernels.CollatzSteps(1 + rng.Intn(50000)))
		total += int64(kernels.RMS(weights) * 1e6)
	}
	fmt.Printf("checksum %d\n", total)
}
