# frozen_string_literal: true

# Plain assertions, no test framework: `ruby test/kernels_test.rb`.
require_relative "../kernels"

def check(name, got, want)
  return if got == want || (got.is_a?(Float) && want.is_a?(Float) && got.nan? && want.nan?)
  warn "FAIL #{name}: got #{got.inspect}, want #{want.inspect}"
  exit 1
end

check "count", Kernels.count_eligible_bids([1.0, 2.5, 0.5, 3.0], 1.0), 3
check "count empty", Kernels.count_eligible_bids([], 1.0), 0
check "dot", Kernels.dot([1.0, 2.0, 3.0], [4.0, 5.0, 6.0]), 32.0
check "sum_squares", Kernels.sum_squares([1, -2, 3]), 14
check "sum_squares big", Kernels.sum_squares([3_037_000_500, 3_037_000_500]), 2 * 3_037_000_500**2
check "fnv", Kernels.fnv1a32("abc"), 440_920_331
xs = [1.0, 2.0]
Kernels.scale_in_place(xs, 2.0)
check "scale", xs, [2.0, 4.0]
check "close", Kernels.close_pairs([1.0, 1.0005, 3.0], 0.001), 1
check "collatz", Kernels.collatz_steps(27), 111
check "rms", Kernels.rms([3.0, 4.0]), Math.sqrt(12.5)
check "rms empty", Kernels.rms([]), 0.0
puts "ok"
