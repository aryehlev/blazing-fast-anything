'use strict';
// Representative workload: used for profiling, real-input capture and
// application-level replay (its stdout must be identical with native kernels).
const K = require('./kernels');

// A small deterministic generator (xorshift32), so every run sees the same data.
let state = 1234;
function rand() {
  state ^= state << 13; state >>>= 0;
  state ^= state >>> 17;
  state ^= state << 5; state >>>= 0;
  return state / 4294967296;
}

function main() {
  let total = 0;
  for (let round = 0; round < 300; round++) {
    const readings = new Float64Array(4096);
    for (let i = 0; i < readings.length; i++) readings[i] = Math.round(rand() * 5e4) / 1e4;
    const threshold = 0.5 + Math.round(rand() * 200) / 100;
    total += K.countAbove(readings, threshold);

    const a = new Float64Array(256), b = new Float64Array(256);
    for (let i = 0; i < 256; i++) { a[i] = rand() * 2 - 1; b[i] = rand() * 2 - 1; }
    total += Math.trunc(K.dot(a, b) * 1000);

    const bytes = new Uint8Array(512);
    for (let i = 0; i < bytes.length; i++) bytes[i] = Math.floor(rand() * 256);
    total ^= K.fnv1a(bytes);

    K.scaleInPlace(readings, 1.05);
    total += K.closePairs(readings.subarray(0, 1500), 0.0005);
    const list = Array.from(readings.subarray(0, 300));
    total += K.closePairsList(list, 0.002);
    for (let k = 0; k < 20; k++) total += K.collatzSteps(1 + Math.floor(rand() * 50000));
    total += Math.trunc(K.rms(a) * 1e6);
  }
  console.log(`checksum ${total}`);
}

if (require.main === module) main();
