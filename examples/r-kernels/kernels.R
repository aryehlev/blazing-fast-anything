# The hot paths of a small bidding service, in plain R. Each function states
# its argument types in a leading stopifnot(), which is what BFA reads.

count_eligible_bids <- function(prices, floor) {
  stopifnot(is.double(prices), is.double(floor), length(floor) == 1L)
  n <- 0L
  for (i in seq_along(prices)) {
    if (prices[i] >= floor) n <- n + 1L
  }
  n
}

dot <- function(xs, ys) {
  stopifnot(is.double(xs), is.double(ys), length(xs) == length(ys))
  s <- 0
  for (i in seq_along(xs)) s <- s + xs[i] * ys[i]
  s
}

sum_squares <- function(xs) {
  stopifnot(is.integer(xs))
  s <- 0L
  for (x in xs) s <- s + x * x
  s
}

ADLER_MOD <- 65521L

adler32 <- function(bytes) {
  stopifnot(is.raw(bytes))
  a <- 1L
  b <- 0L
  for (x in bytes) {
    a <- (a + as.integer(x)) %% ADLER_MOD
    b <- (b + a) %% ADLER_MOD
  }
  b * 65536 + a
}

close_pairs <- function(xs, eps) {
  stopifnot(is.double(xs), is.double(eps), length(eps) == 1L)
  n <- length(xs)
  count <- 0L
  i <- 1L
  while (i < n) {
    j <- i + 1L
    while (j <= n) {
      if (abs(xs[i] - xs[j]) < eps) count <- count + 1L
      j <- j + 1L
    }
    i <- i + 1L
  }
  count
}

collatz_steps <- function(n) {
  stopifnot(is.integer(n), length(n) == 1L)
  steps <- 0L
  while (n != 1L) {
    if (n %% 2L == 0L) n <- n %/% 2L else n <- 3L * n + 1L
    steps <- steps + 1L
  }
  steps
}

rms <- function(xs) {
  stopifnot(is.double(xs))
  s <- 0
  for (x in xs) s <- s + x^2
  sqrt(s / length(xs))
}
