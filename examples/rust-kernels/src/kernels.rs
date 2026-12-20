//! Hot paths of an (illustrative) real-time bidding service. Every function
//! here is plain safe Rust; BFA reads the types from the signatures.

const FNV_OFFSET: i64 = -3_750_763_034_362_895_579; // 0xcbf2_9ce4_8422_2325 as i64
const FNV_PRIME: i64 = 1_099_511_628_211;

/// Bids at or above the floor price.
pub fn count_eligible_bids(prices: &[f64], floor: f64) -> usize {
    let mut n = 0;
    for &p in prices {
        if p >= floor {
            n += 1;
        }
    }
    n
}

pub fn dot(a: &[f64], b: &[f64]) -> f64 {
    let mut s = 0.0;
    for i in 0..a.len() {
        s += a[i] * b[i];
    }
    s
}

/// FNV-1a over the key's bytes, as a signed 64-bit value.
pub fn fnv1a(key: &[u8]) -> i64 {
    let mut h = FNV_OFFSET;
    for &b in key {
        h = (h ^ b as i64).wrapping_mul(FNV_PRIME);
    }
    h
}

pub fn scale_in_place(xs: &mut [f64], k: f64) {
    for x in xs.iter_mut() {
        *x *= k;
    }
}

/// Pairs of prices closer than `eps`.
pub fn close_pairs(xs: &[f64], eps: f64) -> usize {
    let mut n = 0;
    for i in 0..xs.len() {
        for j in i + 1..xs.len() {
            if (xs[i] - xs[j]).abs() < eps {
                n += 1;
            }
        }
    }
    n
}

/// Never terminates for n <= 0: bfa.toml restricts the domain.
pub fn collatz_steps(mut n: i64) -> i64 {
    let mut steps = 0;
    while n != 1 {
        n = if n % 2 == 0 { n / 2 } else { 3 * n + 1 };
        steps += 1;
    }
    steps
}

pub fn rms(xs: &[f64]) -> f64 {
    if xs.is_empty() {
        return 0.0;
    }
    let mut s = 0.0;
    for &x in xs {
        s += x * x;
    }
    (s / xs.len() as f64).sqrt()
}
