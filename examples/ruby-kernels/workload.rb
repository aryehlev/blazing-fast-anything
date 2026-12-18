# frozen_string_literal: true

# Representative workload: used for profiling, real-input capture and
# application-level replay (its stdout must be identical with native kernels).
require_relative "kernels"

def main
  rng = Random.new(1234)
  total = 0
  200.times do
    prices = Array.new(512) { (rng.rand * 5.0).round(4) }
    floor = (0.5 + rng.rand * 2.0).round(2)
    total += Kernels.count_eligible_bids(prices, floor)
    feats = Array.new(64) { rng.rand * 2.0 - 1.0 }
    weights = Array.new(64) { rng.rand * 2.0 - 1.0 }
    total += (Kernels.dot(feats, weights) * 1000).to_i
    total += Kernels.sum_squares(Array.new(256) { rng.rand(-1000..1000) })
    key = "user-#{rng.rand(1_000_000)}|slot-#{rng.rand(100)}"
    total ^= Kernels.fnv1a32(key)
    Kernels.scale_in_place(prices, 1.05)
    total += Kernels.close_pairs(prices[0, 160], 0.001)
    total += Kernels.collatz_steps(rng.rand(1..50_000))
    total += (Kernels.rms(weights) * 1e6).to_i
  end
  puts "checksum #{total}"
end

main if __FILE__ == $PROGRAM_NAME
