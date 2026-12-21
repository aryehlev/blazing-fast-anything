# Plain checks, no test framework: `Rscript test/test_kernels.R` (from the project root).
source("kernels.R")

check <- function(name, got, want) {
  if (!identical(got, want)) {
    message(sprintf("FAIL %s: got %s, want %s", name, deparse(got), deparse(want)))
    quit(save = "no", status = 1L)
  }
}
error_of <- function(expr) tryCatch({
  expr
  "no error"
}, error = function(e) "error")

check("count", count_eligible_bids(c(1, 2.5, 0.5, 3), 1), 3L)
check("count empty", count_eligible_bids(numeric(0), 1), 0L)
check("count integers", error_of(count_eligible_bids(1:3, 2)), "error")
check("count NA", error_of(count_eligible_bids(c(1, NA), 0)), "error")
check("dot", dot(c(1, 2, 3), c(4, 5, 6)), 32)
check("dot short", error_of(dot(c(1, 2), 1)), "error")
check("sum_squares", sum_squares(c(1L, -2L, 3L)), 14L)
check("sum_squares overflow", suppressWarnings(sum_squares(c(46341L, 1L))), NA_integer_)
check("adler32", adler32(charToRaw("Wikipedia")), 300286872)
check("adler32 empty", adler32(raw(0)), 1)
check("close", close_pairs(c(1, 1.0005, 3), 0.001), 1L)
check("collatz", collatz_steps(27L), 111L)
check("rms", rms(c(3, 4)), sqrt(12.5))
check("rms empty", rms(numeric(0)), NaN)
cat("ok\n")
