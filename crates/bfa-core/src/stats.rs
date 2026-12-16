//! Benchmark statistics.
//!
//! A candidate is declared faster only when the *lower* bound of a bootstrap
//! confidence interval for `median(baseline) / median(candidate)` exceeds
//! `1 + max(min_improvement, observed_noise)`. One lucky run is never enough.

use crate::rng::Rng;
use serde::{Deserialize, Serialize};

pub fn median(xs: &[f64]) -> f64 {
    quantile(xs, 0.5)
}

/// Linear-interpolated quantile, q in [0, 1].
pub fn quantile(xs: &[f64], q: f64) -> f64 {
    if xs.is_empty() {
        return f64::NAN;
    }
    let mut v: Vec<f64> = xs.to_vec();
    v.sort_by(|a, b| a.total_cmp(b));
    let pos = q.clamp(0.0, 1.0) * (v.len() - 1) as f64;
    let lo = pos.floor() as usize;
    let hi = pos.ceil() as usize;
    v[lo] + (v[hi] - v[lo]) * (pos - lo as f64)
}

pub fn mean(xs: &[f64]) -> f64 {
    xs.iter().sum::<f64>() / xs.len() as f64
}

/// Median absolute deviation, scaled to be comparable with a standard deviation.
pub fn mad(xs: &[f64]) -> f64 {
    let m = median(xs);
    let dev: Vec<f64> = xs.iter().map(|x| (x - m).abs()).collect();
    1.4826 * median(&dev)
}

/// Robust relative spread of a sample (MAD / median).
pub fn relative_noise(xs: &[f64]) -> f64 {
    let m = median(xs);
    if m <= 0.0 { 0.0 } else { mad(xs) / m }
}

#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq)]
pub enum Metric {
    Median,
    P90,
    Mean,
}

impl Metric {
    pub fn eval(self, xs: &[f64]) -> f64 {
        match self {
            Metric::Median => median(xs),
            Metric::P90 => quantile(xs, 0.9),
            Metric::Mean => mean(xs),
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct SpeedupEstimate {
    /// Point estimate of baseline/candidate.
    pub speedup: f64,
    pub ci_low: f64,
    pub ci_high: f64,
    pub confidence: f64,
    /// Two-sided Mann–Whitney U p-value (normal approximation).
    pub p_value: f64,
    pub baseline: f64,
    pub candidate: f64,
    /// Max relative noise observed in either sample.
    pub noise: f64,
    pub samples: usize,
}

impl SpeedupEstimate {
    /// The improvement is real and large enough to matter.
    pub fn is_improvement(&self, min_improvement: f64) -> bool {
        self.ci_low > 1.0 + min_improvement.max(self.noise) && self.p_value < (1.0 - self.confidence)
    }

    pub fn describe(&self) -> String {
        format!(
            "{:.2}x [{:.0}% CI {:.2}x–{:.2}x, p={:.2e}, noise {:.1}%]",
            self.speedup,
            self.confidence * 100.0,
            self.ci_low,
            self.ci_high,
            self.p_value,
            self.noise * 100.0
        )
    }
}

/// Bootstrap CI for metric(baseline)/metric(candidate).
pub fn compare_samples(
    baseline: &[f64],
    candidate: &[f64],
    metric: Metric,
    confidence: f64,
    seed: u64,
) -> SpeedupEstimate {
    let b = metric.eval(baseline);
    let c = metric.eval(candidate);
    let mut rng = Rng::new(seed);
    let iters = 2000;
    let mut ratios = Vec::with_capacity(iters);
    let mut rb = vec![0.0; baseline.len()];
    let mut rc = vec![0.0; candidate.len()];
    for _ in 0..iters {
        for x in rb.iter_mut() {
            *x = baseline[rng.below(baseline.len() as u64) as usize];
        }
        for x in rc.iter_mut() {
            *x = candidate[rng.below(candidate.len() as u64) as usize];
        }
        let m = metric.eval(&rc);
        if m > 0.0 {
            ratios.push(metric.eval(&rb) / m);
        }
    }
    let alpha = (1.0 - confidence) / 2.0;
    SpeedupEstimate {
        speedup: if c > 0.0 { b / c } else { f64::INFINITY },
        ci_low: quantile(&ratios, alpha),
        ci_high: quantile(&ratios, 1.0 - alpha),
        confidence,
        p_value: mann_whitney_p(baseline, candidate),
        baseline: b,
        candidate: c,
        noise: relative_noise(baseline).max(relative_noise(candidate)),
        samples: baseline.len().min(candidate.len()),
    }
}

/// Two-sided Mann–Whitney U test p-value using the normal approximation with
/// tie correction.
pub fn mann_whitney_p(a: &[f64], b: &[f64]) -> f64 {
    let n1 = a.len() as f64;
    let n2 = b.len() as f64;
    if a.is_empty() || b.is_empty() {
        return 1.0;
    }
    let mut all: Vec<(f64, usize)> =
        a.iter().map(|&x| (x, 0)).chain(b.iter().map(|&x| (x, 1))).collect();
    all.sort_by(|x, y| x.0.total_cmp(&y.0));
    let mut ranks = vec![0.0; all.len()];
    let mut tie_term = 0.0;
    let mut i = 0;
    while i < all.len() {
        let mut j = i;
        while j + 1 < all.len() && all[j + 1].0 == all[i].0 {
            j += 1;
        }
        let r = (i + j) as f64 / 2.0 + 1.0;
        ranks[i..=j].fill(r);
        let t = (j - i + 1) as f64;
        tie_term += t * t * t - t;
        i = j + 1;
    }
    let r1: f64 = all.iter().zip(&ranks).filter(|(x, _)| x.1 == 0).map(|(_, r)| r).sum();
    let u1 = r1 - n1 * (n1 + 1.0) / 2.0;
    let mu = n1 * n2 / 2.0;
    let n = n1 + n2;
    let sigma2 = n1 * n2 / 12.0 * ((n + 1.0) - tie_term / (n * (n - 1.0)));
    if sigma2 <= 0.0 {
        return 1.0;
    }
    let z = ((u1 - mu).abs() - 0.5).max(0.0) / sigma2.sqrt();
    (2.0 * (1.0 - normal_cdf(z))).clamp(0.0, 1.0)
}

fn normal_cdf(z: f64) -> f64 {
    0.5 * (1.0 + erf(z / std::f64::consts::SQRT_2))
}

/// Abramowitz–Stegun 7.1.26 (|error| < 1.5e-7).
fn erf(x: f64) -> f64 {
    let s = x.signum();
    let x = x.abs();
    let t = 1.0 / (1.0 + 0.327_591_1 * x);
    let y = 1.0
        - (((((1.061_405_429 * t - 1.453_152_027) * t) + 1.421_413_741) * t - 0.284_496_736) * t
            + 0.254_829_592)
            * t
            * (-x * x).exp();
    s * y
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn quantiles() {
        assert_eq!(median(&[3.0, 1.0, 2.0]), 2.0);
        assert_eq!(median(&[1.0, 2.0, 3.0, 4.0]), 2.5);
        assert_eq!(quantile(&[1.0, 2.0, 3.0, 4.0, 5.0], 0.0), 1.0);
    }

    #[test]
    fn detects_real_speedup_and_rejects_noise() {
        let mut r = Rng::new(1);
        let base: Vec<f64> = (0..30).map(|_| 100.0 + r.f64() * 4.0).collect();
        let fast: Vec<f64> = (0..30).map(|_| 50.0 + r.f64() * 2.0).collect();
        let same: Vec<f64> = (0..30).map(|_| 100.0 + r.f64() * 4.0).collect();
        let e = compare_samples(&base, &fast, Metric::Median, 0.95, 3);
        assert!(e.speedup > 1.9 && e.speedup < 2.1, "{e:?}");
        assert!(e.is_improvement(0.05));
        let n = compare_samples(&base, &same, Metric::Median, 0.95, 3);
        assert!(!n.is_improvement(0.05), "{n:?}");
    }

    #[test]
    fn mann_whitney_sanity() {
        let a: Vec<f64> = (0..20).map(|x| x as f64).collect();
        let b: Vec<f64> = (100..120).map(|x| x as f64).collect();
        assert!(mann_whitney_p(&a, &b) < 1e-6);
        assert!(mann_whitney_p(&a, &a) > 0.9);
    }
}
