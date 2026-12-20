'use strict';
// Unit tests (plain node, no framework): `node test/kernels.test.js` prints "ok".
const assert = require('assert');
const K = require('../kernels');

const f = (...xs) => Float64Array.from(xs);
assert.strictEqual(K.countAbove(f(1, 2.5, 3, 0.5), 2.5), 2);
assert.strictEqual(K.countAbove(f(), 1), 0);
assert.strictEqual(K.countAbove(f(NaN, 1), 0), 1);
assert.strictEqual(K.dot(f(1, 2, 3), f(4, 5, 6)), 32);
assert.ok(Number.isNaN(K.dot(f(1, 2), f(1))));
assert.strictEqual(K.fnv1a(new Uint8Array(0)), 2166136261);
assert.strictEqual(K.fnv1a(Buffer.from('a')), 0xe40c292c);
const xs = f(1, -2, 0.5);
K.scaleInPlace(xs, 2);
assert.deepStrictEqual(Array.from(xs), [2, -4, 1]);
assert.strictEqual(K.closePairs(f(1, 1.05, 3, 3.01), 0.1), 2);
assert.strictEqual(K.closePairsList([1, 1.05, 3, 3.01], 0.1), 2);
assert.strictEqual(K.closePairsList([1, '1.05'], 0.1), 1);
assert.strictEqual(K.collatzSteps(1), 0);
assert.strictEqual(K.collatzSteps(27), 111);
assert.strictEqual(K.rms(f(3, 4)), Math.sqrt(12.5));
assert.strictEqual(K.rms(f()), 0);
console.log('ok');
