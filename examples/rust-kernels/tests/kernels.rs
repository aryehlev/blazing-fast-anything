//! Plain assertions on the kernels: `cargo test`.

use rust_kernels::kernels::*;

#[test]
fn counts() {
    assert_eq!(count_eligible_bids(&[1.0, 2.5, 0.5, 3.0], 1.0), 3);
    assert_eq!(count_eligible_bids(&[], 1.0), 0);
    assert_eq!(count_eligible_bids(&[f64::NAN, 1.0], 0.5), 1);
}

#[test]
fn dots() {
    assert_eq!(dot(&[1.0, 2.0, 3.0], &[4.0, 5.0, 6.0]), 32.0);
    assert_eq!(dot(&[], &[]), 0.0);
}

#[test]
fn hashes() {
    assert_eq!(fnv1a(b""), -3_750_763_034_362_895_579);
    assert_eq!(fnv1a(b"a"), 0xaf63_dc4c_8601_ec8c_u64 as i64);
}

#[test]
fn scales() {
    let mut xs = [1.0, -2.0, 0.5];
    scale_in_place(&mut xs, 2.0);
    assert_eq!(xs, [2.0, -4.0, 1.0]);
}

#[test]
fn pairs() {
    assert_eq!(close_pairs(&[1.0, 1.0005, 3.0], 0.001), 1);
    let xs: Vec<f64> = (0..300).map(|i| i as f64 * 0.001).collect();
    assert_eq!(close_pairs(&xs, 0.0015), 299);
    assert_eq!(close_pairs(&xs, -1.0), 0);
}

#[test]
fn collatz() {
    assert_eq!(collatz_steps(1), 0);
    assert_eq!(collatz_steps(27), 111);
}

#[test]
fn root_mean_square() {
    assert_eq!(rms(&[3.0, 4.0]), 12.5f64.sqrt());
    assert_eq!(rms(&[]), 0.0);
}
