# Representative workload: used for profiling, real-input capture and
# application-level replay (its stdout must be identical with native kernels).
source("kernels.R")

set.seed(1234)
total <- 0
for (round in 1:120) {
  prices <- round(runif(2048) * 5, 4)
  reserve <- round(0.5 + runif(1) * 2, 2)
  total <- total + count_eligible_bids(prices, reserve)
  feats <- runif(256) * 2 - 1
  weights <- runif(256) * 2 - 1
  total <- total + floor(dot(feats, weights) * 1000)
  ints <- sample.int(2001L, 256L, replace = TRUE) - 1001L
  total <- total + sum_squares(ints)
  key <- charToRaw(sprintf("user-%d|slot-%d", sample.int(1000000L, 1L) - 1L, sample.int(100L, 1L) - 1L))
  total <- total + adler32(key) %% 1000
  window <- prices[1:400] * 1.05
  total <- total + close_pairs(window, 0.001)
  total <- total + collatz_steps(sample.int(50000L, 1L))
  total <- total + floor(rms(weights) * 1e6)
}
cat(sprintf("checksum %.0f\n", total))
