// See shapes.js. The keys of a map compare like ==, but an interface may hold a value that has no hash.
package main

import (
	"fmt"
	"math"
	"regexp"
	"slices"
	"sort"
	"strings"
)

type id int

type point struct {
	x, y int
	Name string `json:"name"`
}

type loose struct{ v any }

func okFlag(values []int) []int {
	var output []int
	for _, x := range values {
		found := false
		for _, y := range output {
			if x == y {
				found = true
				break
			}
		}
		if !found {
			output = append(output, x)
		}
	}
	return output
}

func okContains(values []string) []string {
	seen := []string{}
	for _, v := range values {
		if !slices.Contains(seen, v) {
			seen = append(seen, v)
		}
	}
	sort.Strings(seen)
	return seen
}

func okLabel(values []float64) (seen2 []float64) {
	seen := make([]float64, 0, len(values))
next:
	for i := 0; i < len(values); i++ {
		for j := range seen {
			if seen[j] == values[i] {
				continue next
			}
		}
		seen = append(seen, values[i])
	}
	return seen
}

func okStruct(values []point) int {
	var seen []point
	for _, v := range values {
		if slices.Index(seen, v) >= 0 {
			continue
		}
		seen = append(seen, v)
	}
	return len(seen)
}

func okPointer(values []*point) int {
	seen := make([]*point, 0)
	for _, v := range values {
		dup := false
		for i := 0; i < len(seen); i++ {
			if seen[i] == v {
				dup = true
			}
		}
		if dup {
			continue
		}
		seen = append(seen, v)
	}
	return len(seen)
}

func okComputed(values []string) []id {
	var seen []id
	for _, v := range values {
		if slices.Index(seen, id(len(v))) == -1 {
			seen = append(seen, id(len(v)))
		}
	}
	return seen
}

func okPattern(words []string) (n int) {
	for _, w := range words {
		if regexp.MustCompile(`^[a-m]+$`).MatchString(w) {
			n++
		}
	}
	return
}

func noInterface(values []any) []any {
	var seen []any
	for _, v := range values {
		if !slices.Contains(seen, v) {
			seen = append(seen, v)
		}
	}
	return seen
}

func noHidden(values []loose) int {
	var seen []loose
	for _, v := range values {
		if !slices.Contains(seen, v) {
			seen = append(seen, v)
		}
	}
	return len(seen)
}

func noGeneric[T comparable](values []T) []T {
	var seen []T
	for _, v := range values {
		if !slices.Contains(seen, v) {
			seen = append(seen, v)
		}
	}
	return seen
}

func noMany(groups [][]int) []int {
	var seen []int
	for _, g := range groups {
		if !slices.Contains(seen, g[0]) {
			seen = append(seen, g...)
		}
	}
	return seen
}

func noShort(values []int) []int {
	var seen []int
	for _, v := range values {
		if !slices.Contains(seen, v) {
			seen = append(seen, v)
		}
		if len(seen) > 2 {
			seen = seen[:1]
		}
	}
	return seen
}

func noChanged(values []int) []int {
	var seen []int
	for _, v := range values {
		if !slices.Contains(seen, v) {
			seen = append(seen, v)
		}
		seen[0]++
	}
	return seen
}

func noPointer(values []int) []int {
	var seen []int
	p := &seen
	for _, v := range values {
		if !slices.Contains(seen, v) {
			seen = append(seen, v)
		}
		if len(*p) > 2 {
			*p = nil
		}
	}
	return seen
}

func noFunc(values []int) []int {
	var seen []int
	add := func(v int) { seen = append(seen, v) }
	for _, v := range values {
		if !slices.Contains(seen, v) {
			add(v)
			seen = append(seen, v)
		}
	}
	return seen
}

func main() {
	nan := math.NaN()
	p, q := &point{1, 2, "a"}, &point{1, 2, "a"}
	for _, v := range [][]int{{3, 1, 2, 3, 1}, {}, {1, 1, 1}, {5, 4, 3, 2, 1, 5}} {
		fmt.Println(okFlag(v), okFlag(v) == nil, noShort(v), noChanged(v), noPointer(v), noFunc(v), noGeneric(v))
	}
	words := strings.Fields("b a b c a B abc xyz")
	fmt.Println(okContains(words), okComputed(words), okPattern(words))
	fmt.Println(okLabel([]float64{1, nan, 0, math.Copysign(0, -1), nan, 1}))
	fmt.Println(okStruct([]point{*p, *q, {2, 1, "a"}, {1, 2, "b"}}), okPointer([]*point{p, q, p, nil, nil}))
	fmt.Println(noInterface([]any{1, "1", 1.0, 1, nil, nil}), noHidden([]loose{{1}, {1}, {"1"}}), noMany([][]int{{1, 1}, {1, 2}, {2, 3}}))
}
