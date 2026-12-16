//! Amdahl's-law estimates: is an optimization worth its cost?

/// Overall speedup when a fraction `f` of runtime is sped up by factor `s`.
pub fn overall_speedup(f: f64, s: f64) -> f64 {
    let f = f.clamp(0.0, 1.0);
    if s <= 0.0 {
        return 0.0;
    }
    1.0 / ((1.0 - f) + f / s)
}

/// Combined speedup when several disjoint fractions are each accelerated.
pub fn overall_speedup_multi(parts: &[(f64, f64)]) -> f64 {
    let total_f: f64 = parts.iter().map(|(f, _)| f.clamp(0.0, 1.0)).sum::<f64>().min(1.0);
    let rest = 1.0 - total_f;
    let accel: f64 = parts.iter().map(|(f, s)| f.clamp(0.0, 1.0) / s.max(1e-12)).sum();
    1.0 / (rest + accel)
}

/// Fraction of CPU time saved, e.g. 1.43x overall => 30% reduction.
pub fn cpu_reduction(overall: f64) -> f64 {
    if overall <= 0.0 {
        0.0
    } else {
        1.0 - 1.0 / overall
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plan_example() {
        // 40% of CPU time, 4x faster hot path => 1.43x overall, 30% CPU reduction.
        let o = overall_speedup(0.4, 4.0);
        assert!((o - 1.4286).abs() < 1e-3);
        assert!((cpu_reduction(o) - 0.30).abs() < 1e-9);
        // A 10x faster function that is 0.01% of runtime is irrelevant.
        assert!(overall_speedup(0.0001, 10.0) < 1.0001);
        assert!((overall_speedup_multi(&[(0.4, 4.0)]) - o).abs() < 1e-12);
    }
}
