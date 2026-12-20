//! Representative workload: used for profiling, real-input capture and
//! application-level replay (its stdout must be identical with native kernels).

use rust_kernels::kernels;

struct Rng(u64);

impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }
    fn unit(&mut self) -> f64 {
        (self.next() >> 11) as f64 / (1u64 << 53) as f64
    }
    fn below(&mut self, n: u64) -> u64 {
        self.next() % n
    }
}

fn main() {
    let mut rng = Rng(0x2545_f491_4f6c_dd1d);
    let mut total: i64 = 0;
    for _ in 0..300 {
        let mut prices: Vec<f64> = (0..3000).map(|_| (rng.unit() * 5.0 * 1e4).round() / 1e4).collect();
        let floor = (0.5 + rng.unit() * 2.0 * 100.0).round() / 100.0;
        total += kernels::count_eligible_bids(&prices, floor) as i64;
        let feats: Vec<f64> = (0..64).map(|_| rng.unit() * 2.0 - 1.0).collect();
        let weights: Vec<f64> = (0..64).map(|_| rng.unit() * 2.0 - 1.0).collect();
        total += (kernels::dot(&feats, &weights) * 1000.0) as i64;
        let key = format!("user-{}|slot-{}", rng.below(1_000_000), rng.below(100));
        total ^= kernels::fnv1a(key.as_bytes()) & 0xffff;
        kernels::scale_in_place(&mut prices, 1.05);
        total += kernels::close_pairs(&prices, 0.0005) as i64;
        total += kernels::collatz_steps(1 + rng.below(50_000) as i64);
        total += (kernels::rms(&weights) * 1e6) as i64;
    }
    println!("checksum {total}");
}
