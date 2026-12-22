//! Benchmark statistics.
//!
//! A candidate is declared faster only when the *lower* bound of a bootstrap
//! confidence interval for the speedup exceeds `1 + max(min_improvement,
//! observed_noise)`. One lucky run is never enough.
//!
//! What is compared is measured in rounds: each round runs everything once,
//! one right after the other. A machine that is slow for a while (a shared
//! one, a hot one) then slows all of a round, and the speedup is the median of
//! the rounds' own ratios (`compare_rounds`). Only samples that were not taken
//! in rounds are compared as a whole (`compare_samples`).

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
    if m <= 0.0 {
        0.0
    } else {
        mad(xs) / m
    }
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
    /// Two-sided p-value: Wilcoxon's signed-rank test for rounds, the
    /// Mann–Whitney U test (normal approximation) for other samples.
    pub p_value: f64,
    pub baseline: f64,
    pub candidate: f64,
    /// Relative spread: of the rounds' ratios, or of the noisier sample.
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
pub fn compare_samples(baseline: &[f64], candidate: &[f64], metric: Metric, confidence: f64, seed: u64) -> SpeedupEstimate {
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

/// `ln(a[i] / b[i])`: how two things compared in each round.
pub fn log_ratios(a: &[f64], b: &[f64]) -> Vec<f64> {
    a.iter().zip(b).map(|(x, y)| (x.max(f64::MIN_POSITIVE) / y.max(f64::MIN_POSITIVE)).ln()).collect()
}

/// A bootstrap confidence interval of the median.
pub fn median_interval(xs: &[f64], confidence: f64, rng: &mut Rng) -> (f64, f64) {
    if xs.is_empty() {
        return (f64::NAN, f64::NAN);
    }
    let mut drawn = vec![0.0; xs.len()];
    let medians: Vec<f64> = (0..2000)
        .map(|_| {
            drawn.fill_with(|| xs[rng.below(xs.len() as u64) as usize]);
            median(&drawn)
        })
        .collect();
    let alpha = (1.0 - confidence) / 2.0;
    (quantile(&medians, alpha), quantile(&medians, 1.0 - alpha))
}

/// The speedup of a candidate that was measured in the same rounds as the
/// baseline: `baseline[i]` and `candidate[i]` belong together.
pub fn compare_rounds(baseline: &[f64], candidate: &[f64], confidence: f64, seed: u64) -> SpeedupEstimate {
    let ratios = log_ratios(baseline, candidate);
    let (low, high) = median_interval(&ratios, confidence, &mut Rng::new(seed));
    SpeedupEstimate {
        speedup: median(&ratios).exp(),
        ci_low: low.exp(),
        ci_high: high.exp(),
        confidence,
        p_value: signed_rank_p(&ratios),
        baseline: median(baseline),
        candidate: median(candidate),
        noise: mad(&ratios),
        samples: ratios.len(),
    }
}

/// Two-sided p-value of the Wilcoxon signed-rank test: could differences this
/// large and this one-sided come from a distribution around 0? Exact for up to
/// 60 of them. With fewer than six it is never below 0.05.
pub fn signed_rank_p(differences: &[f64]) -> f64 {
    let mut d: Vec<f64> = differences.iter().copied().filter(|x| *x != 0.0 && !x.is_nan()).collect();
    if d.is_empty() {
        return 1.0;
    }
    d.sort_by(|a, b| a.abs().total_cmp(&b.abs()));
    // Twice the ranks: the mean rank of equal differences may end in one half.
    let mut ranks = vec![0usize; d.len()];
    let mut i = 0;
    while i < d.len() {
        let same = d[i..].iter().take_while(|x| x.abs() == d[i].abs()).count();
        ranks[i..i + same].fill(2 * i + 1 + same);
        i += same;
    }
    let positive: usize = d.iter().zip(&ranks).filter(|(x, _)| **x > 0.0).map(|(_, r)| r).sum();
    let smaller = positive.min(ranks.iter().sum::<usize>() - positive);
    2.0 * if d.len() <= 60 { rank_sum_exact(&ranks, smaller) } else { rank_sum_normal(&ranks, smaller) }.min(0.5)
}

/// The probability that the ranks which win a coin's toss add up to `sum` or less.
fn rank_sum_exact(ranks: &[usize], sum: usize) -> f64 {
    let mut chance = vec![0.0; ranks.iter().sum::<usize>() + 1];
    chance[0] = 1.0;
    for &r in ranks {
        for s in (0..chance.len()).rev() {
            chance[s] = 0.5 * (chance[s] + if s >= r { chance[s - r] } else { 0.0 });
        }
    }
    chance[..=sum].iter().sum()
}

/// The same by the normal approximation, for twice the ranks (sums then lie 2 apart).
fn rank_sum_normal(ranks: &[usize], sum: usize) -> f64 {
    let mean = ranks.iter().sum::<usize>() as f64 / 2.0;
    let sigma = ranks.iter().map(|&r| (r * r) as f64).sum::<f64>().sqrt() / 2.0;
    normal_cdf((sum as f64 + 1.0 - mean) / sigma)
}

/// Two-sided Mann–Whitney U test p-value using the normal approximation with
/// tie correction.
pub fn mann_whitney_p(a: &[f64], b: &[f64]) -> f64 {
    let n1 = a.len() as f64;
    let n2 = b.len() as f64;
    if a.is_empty() || b.is_empty() {
        return 1.0;
    }
    let mut all: Vec<(f64, usize)> = a.iter().map(|&x| (x, 0)).chain(b.iter().map(|&x| (x, 1))).collect();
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
    let y = 1.0 - (((((1.061_405_429 * t - 1.453_152_027) * t) + 1.421_413_741) * t - 0.284_496_736) * t + 0.254_829_592) * t * (-x * x).exp();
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

    /// A machine with two speeds that take turns, each for a few rounds.
    fn two_speeds(rounds: usize, gain: f64, seed: u64) -> (Vec<f64>, Vec<f64>) {
        let mut r = Rng::new(seed);
        let mut slow = false;
        (0..rounds)
            .map(|_| {
                slow ^= r.chance(0.3);
                let speed = if slow { 1.8 } else { 1.0 };
                (speed * (1.0 + 0.02 * r.f64()), speed / gain * (1.0 + 0.02 * r.f64()))
            })
            .unzip()
    }

    #[test]
    fn rounds_see_through_a_machine_that_changes_its_speed() {
        for seed in 0..20 {
            let (a, b) = two_speeds(15, 1.3, seed);
            let e = compare_rounds(&a, &b, 0.95, 3);
            assert!(e.is_improvement(0.05) && (1.25..1.35).contains(&e.speedup) && e.noise < 0.05, "{e:?}");
            let (a, b) = two_speeds(15, 1.0, seed);
            let e = compare_rounds(&a, &b, 0.95, 3);
            assert!(!e.is_improvement(0.0) && e.speedup < 1.05, "{e:?}");
        }
        let (a, b) = two_speeds(15, 1.3, 1);
        assert!(!compare_samples(&a, &b, Metric::Median, 0.95, 3).is_improvement(0.05), "as a whole, the samples overlap");
    }

    #[test]
    fn signed_rank_sanity() {
        // All of one sign: two of the 2^n ways the signs can fall.
        assert_eq!(signed_rank_p(&[1.0, 2.0, 3.0, 4.0, 5.0]), 2.0 / 32.0);
        assert_eq!(signed_rank_p(&[-1.0, -2.0, -3.0, -4.0, -5.0, -6.0]), 2.0 / 64.0);
        assert_eq!(signed_rank_p(&[0.5; 7]), 2.0 / 128.0);
        // Rank sums 1, 2 and 5 of 10: (1 + 1), (1 + 1 + 1) and all of the 16 ways, twice.
        assert_eq!(signed_rank_p(&[-1.0, 2.0, 3.0, 4.0]), 4.0 / 16.0);
        assert_eq!(signed_rank_p(&[1.0, -2.0, 3.0, 4.0]), 6.0 / 16.0);
        assert_eq!(signed_rank_p(&[-1.0, 2.0, 3.0, -4.0]), 1.0);
        assert_eq!(signed_rank_p(&[]), 1.0);
        assert_eq!(signed_rank_p(&[0.0; 9]), 1.0);
        let ranks: Vec<usize> = (1..=60).map(|i| 2 * i).collect();
        for sum in [900, 1200, 1400, 1700, 1830] {
            let (exact, near) = (rank_sum_exact(&ranks, sum), rank_sum_normal(&ranks, sum));
            assert!((exact - near).abs() < 0.002, "{sum}: {exact} {near}");
        }
    }

    #[test]
    fn mann_whitney_sanity() {
        let a: Vec<f64> = (0..20).map(|x| x as f64).collect();
        let b: Vec<f64> = (100..120).map(|x| x as f64).collect();
        assert!(mann_whitney_p(&a, &b) < 1e-6);
        assert!(mann_whitney_p(&a, &a) > 0.9);
    }
}
