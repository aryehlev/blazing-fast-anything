'use strict';

// Hot paths of an (illustrative) sensor-analytics service. Types are JSDoc
// tags, which BFA reads: `number` is a double, typed arrays are passed
// without copying, `number[]` is a plain Array of numbers.

const FNV_OFFSET = 2166136261;
const FNV_PRIME = 16777619;

/**
 * How many readings reach the threshold.
 * @param {Float64Array} xs
 * @param {number} threshold
 * @returns {number}
 */
function countAbove(xs, threshold) {
  let n = 0;
  for (let i = 0; i < xs.length; i++) {
    if (xs[i] >= threshold) n++;
  }
  return n;
}

/**
 * @param {Float64Array} a
 * @param {Float64Array} b
 * @returns {number}
 */
function dot(a, b) {
  let s = 0;
  for (let i = 0; i < a.length; i++) {
    s += a[i] * b[i];
  }
  return s;
}

/**
 * 32-bit FNV-1a of a byte string.
 * @param {Uint8Array} bytes
 * @returns {number}
 */
function fnv1a(bytes) {
  let h = FNV_OFFSET;
  for (let i = 0; i < bytes.length; i++) {
    h ^= bytes[i];
    h = Math.imul(h, FNV_PRIME);
  }
  return h >>> 0;
}

/**
 * @param {Float64Array} xs
 * @param {number} k
 */
function scaleInPlace(xs, k) {
  for (let i = 0; i < xs.length; i++) {
    xs[i] = xs[i] * k;
  }
}

/**
 * Pairs of readings closer than eps.
 * @param {Float64Array} xs
 * @param {number} eps
 * @returns {number}
 */
function closePairs(xs, eps) {
  let n = 0;
  for (let i = 0; i < xs.length; i++) {
    for (let j = i + 1; j < xs.length; j++) {
      if (Math.abs(xs[i] - xs[j]) < eps) n++;
    }
  }
  return n;
}

/**
 * Pairs closer than eps in a plain Array (its elements are read one by one
 * at the boundary, so only quadratic work pays for that).
 * @param {number[]} xs
 * @param {number} eps
 * @returns {number}
 */
function closePairsList(xs, eps) {
  let n = 0;
  for (let i = 0; i < xs.length; i++) {
    for (let j = i + 1; j < xs.length; j++) {
      if (Math.abs(xs[i] - xs[j]) < eps) n++;
    }
  }
  return n;
}

/**
 * Steps of the Collatz map from seed. Never ends for seed < 1 (the loop
 * reaches 0): bfa.toml restricts the domain.
 * @param {number} seed
 * @returns {number}
 */
function collatzSteps(seed) {
  let n = seed | 0;
  let steps = 0;
  while (n !== 1) {
    n = (n & 1) === 0 ? n >> 1 : 3 * n + 1;
    steps++;
  }
  return steps;
}

/**
 * Root mean square.
 * @param {Float64Array} xs
 * @returns {number}
 */
function rms(xs) {
  if (xs.length === 0) return 0;
  let s = 0;
  for (let i = 0; i < xs.length; i++) {
    s += xs[i] * xs[i];
  }
  return Math.sqrt(s / xs.length);
}

module.exports = { countAbove, dot, fnv1a, scaleInPlace, closePairs, closePairsList, collatzSteps, rms };
