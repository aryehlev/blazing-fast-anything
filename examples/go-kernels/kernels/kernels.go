// Package kernels holds the hot paths of an (illustrative) real-time bidding
// service: examples/ruby-kernels in Go. BFA reads the types from Go itself.
package kernels

import "math"

const (
	fnvOffset = -3750763034362895579 // FNV-1a's 14695981039346656037, as an int64
	fnvPrime  = 1099511628211
)

// CountEligibleBids counts the prices at or above the floor.
func CountEligibleBids(prices []float64, floor float64) int {
	n := 0
	for _, p := range prices {
		if p >= floor {
			n++
		}
	}
	return n
}

// Dot is the dot product of a and b (b at least as long as a).
func Dot(a, b []float64) float64 {
	s := 0.0
	for i := range a {
		s += a[i] * b[i]
	}
	return s
}

// SumSquares adds the squares of xs, wrapping around like all int arithmetic.
func SumSquares(xs []int) int {
	s := 0
	for _, x := range xs {
		s += x * x
	}
	return s
}

// Hash64 is FNV-1a over the bytes of a key, in int64 arithmetic.
func Hash64(key []byte) int64 {
	h := int64(fnvOffset)
	for _, b := range key {
		h ^= int64(b)
		h *= fnvPrime
	}
	return h
}

// ScaleInPlace multiplies every element of xs by k.
func ScaleInPlace(xs []float64, k float64) {
	for i := range xs {
		xs[i] *= k
	}
}

// ClosePairs counts the pairs of xs closer than eps.
func ClosePairs(xs []float64, eps float64) int {
	n := 0
	for i := range xs {
		for j := i + 1; j < len(xs); j++ {
			if math.Abs(xs[i]-xs[j]) < eps {
				n++
			}
		}
	}
	return n
}

// CollatzSteps never terminates for n <= 0: bfa.toml restricts the domain.
func CollatzSteps(n int) int {
	steps := 0
	for n != 1 {
		if n%2 == 0 {
			n /= 2
		} else {
			n = 3*n + 1
		}
		steps++
	}
	return steps
}

// RMS is the root mean square of xs (0 for none).
func RMS(xs []float64) float64 {
	if len(xs) == 0 {
		return 0
	}
	s := 0.0
	for _, x := range xs {
		s += x * x
	}
	return math.Sqrt(s / float64(len(xs)))
}
