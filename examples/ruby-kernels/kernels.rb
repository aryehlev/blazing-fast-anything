# frozen_string_literal: true

# Hot paths of an (illustrative) real-time bidding service. Types are
# RBS-inline signatures (`#: (...) -> ...`), which BFA reads.
module Kernels
  FNV_PRIME = 16_777_619
  FNV_OFFSET = 2_166_136_261

  #: (Array[Float], Float) -> Integer
  def self.count_eligible_bids(prices, floor)
    n = 0
    prices.each { |p| n += 1 if p >= floor }
    n
  end

  #: (Array[Float], Array[Float]) -> Float
  def self.dot(a, b)
    s = 0.0
    a.each_index { |i| s += a[i] * b[i] }
    s
  end

  #: (Array[Integer]) -> Integer
  def self.sum_squares(xs)
    s = 0
    xs.each { |x| s += x * x }
    s
  end

  #: (String) -> Integer
  def self.fnv1a32(key)
    h = FNV_OFFSET
    key.each_byte { |b| h = ((h ^ b) * FNV_PRIME) & 0xFFFF_FFFF }
    h
  end

  #: (Array[Float], Float) -> void
  def self.scale_in_place(xs, k)
    xs.each_index { |i| xs[i] = xs[i] * k }
    nil
  end

  #: (Array[Float], Float) -> Integer
  def self.close_pairs(xs, eps)
    n = 0
    i = 0
    while i < xs.size
      j = i + 1
      while j < xs.size
        n += 1 if (xs[i] - xs[j]).abs < eps
        j += 1
      end
      i += 1
    end
    n
  end

  # Never terminates for n <= 0: bfa.toml restricts the domain.
  #: (Integer) -> Integer
  def self.collatz_steps(n)
    steps = 0
    while n != 1
      n = n.even? ? n / 2 : 3 * n + 1
      steps += 1
    end
    steps
  end

  #: (Array[Float]) -> Float
  def self.rms(xs)
    return 0.0 if xs.empty?
    s = 0.0
    xs.each { |x| s += x * x }
    Math.sqrt(s / xs.size)
  end
end
