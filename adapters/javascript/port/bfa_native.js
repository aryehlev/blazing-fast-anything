'use strict';
// Native kernels for this project, generated and verified by BlazinglyFastAnything.
//
// Each kernel in kernels.json replaces one function a CommonJS module
// exports. The kernel is the verified assembly in kernels/<symbol>/kernel.s;
// the boundary glue (glue.s, also assembly) is a Node-API addon that checks
// every argument's type exactly, passes typed arrays without copying and, for
// any input the kernel does not handle, calls the original function with the
// untouched arguments. Behaviour is unchanged; only speed differs.
//
//     node bfa_native/build.js      # assemble and link (clang, cc or gcc as driver)
//     BFA_DISABLE=1                 # run the original JavaScript everywhere
//
// The hook at the end of a ported module calls install(module, __filename,
// {NAME: () => NAME, ...}), with the module constants its kernels have built
// in, and install() replaces the module's exports. Calls that go through the
// exports (from other modules, or `module.exports.f(...)`) reach the kernel;
// a call inside the module by the function's own name still runs the original.
//
// A kernel is installed only if: this is the main thread; the export is still
// a function whose source text is exactly the one that was verified, and the
// module constants it reads have the values they had; the platform and CPU
// match what it was built for (kernels.json `target`; CPU extensions from
// /proc/cpuinfo on Linux, sysctl through the glue on macOS); it was built from
// the assembly that is here; and the Math functions it relies on are the
// built-in ones. Otherwise the original stays.
//
// The installed function is a small wrapper (wrapNative) around the glue's:
// on every call it checks in JavaScript that `Math` and the Math functions the
// kernel uses are still the built-in ones, and reads `.length` of the
// typed arrays whose length the function reads, exactly as the original
// would; the glue checks those values and every argument, and runs the
// original when anything differs.

const fs = require('fs');
const path = require('path');

const HERE = __dirname;
const ROOT = path.dirname(HERE);
const BUILD = path.join(HERE, '_build');
const ARCH = { x64: 'x86_64', arm64: 'aarch64', x86_64: 'x86_64', aarch64: 'aarch64' };
// macOS reports CPU features through sysctl, under other names: [cpuinfo name, macOS name]. x86-64
// names are words of machdep.cpu.{features,leaf7_features,extfeatures}; AArch64 names are
// hw.optional.<name> keys set to 1. BFA's engine (toolchain.rs) uses the same tables.
const DARWIN_X86 = [
  ['pni', 'SSE3'], ['ssse3', 'SSSE3'], ['sse4_1', 'SSE4.1'], ['sse4_2', 'SSE4.2'], ['popcnt', 'POPCNT'],
  ['cx16', 'CX16'], ['lahf_lm', 'LAHF'], ['movbe', 'MOVBE'], ['avx', 'AVX1.0'], ['avx2', 'AVX2'], ['fma', 'FMA'],
  ['f16c', 'F16C'], ['bmi1', 'BMI1'], ['bmi2', 'BMI2'], ['abm', 'LZCNT'], ['avx512f', 'AVX512F'],
  ['avx512dq', 'AVX512DQ'], ['avx512bw', 'AVX512BW'], ['avx512vl', 'AVX512VL'], ['avx512cd', 'AVX512CD'],
  ['avx512ifma', 'AVX512IFMA'], ['avx512vbmi', 'AVX512VBMI'], ['aes', 'AES'], ['pclmulqdq', 'PCLMULQDQ'],
  ['sha_ni', 'SHA'], ['adx', 'ADX'], ['rdrand', 'RDRAND'], ['rdseed', 'RDSEED'], ['3dnowprefetch', 'PREFETCHW'],
];
const DARWIN_ARM = [
  ['asimddp', 'arm.FEAT_DotProd'], ['asimdhp', 'arm.FEAT_FP16'], ['fphp', 'arm.FEAT_FP16'], ['i8mm', 'arm.FEAT_I8MM'],
  ['bf16', 'arm.FEAT_BF16'], ['asimdrdm', 'arm.FEAT_RDM'], ['crc32', 'armv8_crc32'], ['crc32', 'arm.FEAT_CRC32'],
  ['atomics', 'arm.FEAT_LSE'], ['atomics', 'armv8_1_atomics'], ['aes', 'arm.FEAT_AES'], ['pmull', 'arm.FEAT_PMULL'],
  ['sha1', 'arm.FEAT_SHA1'], ['sha2', 'arm.FEAT_SHA256'], ['lrcpc', 'arm.FEAT_LRCPC'], ['sha3', 'arm.FEAT_SHA3'],
  ['sha3', 'armv8_2_sha3'], ['sha512', 'arm.FEAT_SHA512'], ['sha512', 'armv8_2_sha512'], ['jscvt', 'arm.FEAT_JSCVT'],
  ['fcma', 'arm.FEAT_FCMA'], ['fcma', 'armv8_3_compnum'], ['frint', 'arm.FEAT_FRINTTS'], ['sve', 'arm.FEAT_SVE'],
  ['sve2', 'arm.FEAT_SVE2'],
];

// Captured when this file loads, so that later changes to these globals cannot reach the wrapper.
const G = globalThis;
const isView = ArrayBuffer.isView;
const construct = Reflect.construct;
const MAX_PARAMS = 7;

const state = {};     // function id -> {state, ...}
const glues = {};     // function id -> the addon's module object
let features = null;

function machine() {
  const arch = ARCH[process.arch] || process.arch;
  const os = process.platform === 'darwin' ? 'macos' : process.platform;
  return [arch, os];
}

function manifest() {
  return JSON.parse(fs.readFileSync(path.join(HERE, 'kernels.json'), 'utf8')).kernels || [];
}

function cpuFeatures(glue) {
  if (features) return features;
  let feats = null;
  try {
    for (const line of fs.readFileSync('/proc/cpuinfo', 'utf8').split('\n')) {
      const i = line.indexOf(':');
      if (i < 0) continue;
      const key = line.slice(0, i).trim();
      if (key === 'flags' || key === 'Features') {
        feats = line.slice(i + 1).trim().split(/\s+/);
        break;
      }
    }
  } catch (e) {
    if (machine()[1] === 'macos' && glue && typeof glue.sysctl === 'function') feats = darwinFeatures(glue);
  }
  if (feats || glue) features = feats || [];
  return feats || [];
}

function darwinFeatures(glue) {
  if (machine()[0] === 'x86_64') {
    const words = [];
    for (const n of ['machdep.cpu.features', 'machdep.cpu.leaf7_features', 'machdep.cpu.extfeatures']) {
      const b = glue.sysctl(n);
      if (b) words.push(...b.toString('latin1').split('\0')[0].toUpperCase().split(/\s+/));
    }
    return DARWIN_X86.filter(([, key]) => words.includes(key)).map(([f]) => f);
  }
  return DARWIN_ARM.filter(([, key]) => {
    const b = glue.sysctl(`hw.optional.${key}`);
    if (!b) return false;
    let v = 0;
    for (let i = 0; i < b.length; i++) v += b[i] * 2 ** (8 * i);
    return v === 1;
  }).map(([f]) => f);
}

// What this machine lacks to run a kernel built for `target` (empty: nothing).
function missing(target, glue) {
  const t = target || {};
  const here = machine();
  if (t.arch !== here[0] || t.os !== here[1]) return [`${t.arch}/${t.os} (this is ${here.join('/')})`];
  const need = t.features || [];
  if (!need.length) return [];
  const have = cpuFeatures(glue);
  return need.filter((f) => !have.includes(f));
}

function builtinMath(name) {
  const f = Math[name];
  return typeof f === 'function' && Function.prototype.toString.call(f) === `function ${name}() { [native code] }`;
}

// The function that replaces `orig`: the glue's `native` with the values it
// checks from JavaScript (see the top of this file). `lengths[i]`: the
// function reads `.length` of parameter i. `names`: the Math functions it uses.
function wrapNative(native, orig, nparams, lengths, names) {
  const M = G.Math;
  const fns = names.map((n) => M[n]);
  const ng = names.length;
  const ok = () => {
    const m = G.Math;
    if (m !== M) return false;
    for (let i = 0; i < ng; i++) if (m[names[i]] !== fns[i]) return false;
    return true;
  };
  const L = lengths.map((want) => (want ? (v) => (isView(v) ? v.length : undefined) : () => undefined));
  const [l0, l1, l2, l3, l4, l5, l6] = L.concat(Array(MAX_PARAMS).fill(() => undefined));
  let w;
  switch (nparams) {
    case 0: w = function () { return new.target ? construct(orig, [], new.target) : native(ok()); }; break;
    case 1: w = function (a) { return new.target ? construct(orig, [a], new.target) : native(a, l0(a), ok()); }; break;
    case 2: w = function (a, b) { return new.target ? construct(orig, [a, b], new.target) : native(a, b, l0(a), l1(b), ok()); }; break;
    case 3: w = function (a, b, c) { return new.target ? construct(orig, [a, b, c], new.target) : native(a, b, c, l0(a), l1(b), l2(c), ok()); }; break;
    case 4: w = function (a, b, c, d) { return new.target ? construct(orig, [a, b, c, d], new.target) : native(a, b, c, d, l0(a), l1(b), l2(c), l3(d), ok()); }; break;
    case 5: w = function (a, b, c, d, e) { return new.target ? construct(orig, [a, b, c, d, e], new.target) : native(a, b, c, d, e, l0(a), l1(b), l2(c), l3(d), l4(e), ok()); }; break;
    case 6: w = function (a, b, c, d, e, f) { return new.target ? construct(orig, [a, b, c, d, e, f], new.target) : native(a, b, c, d, e, f, l0(a), l1(b), l2(c), l3(d), l4(e), l5(f), ok()); }; break;
    case 7: w = function (a, b, c, d, e, f, g) { return new.target ? construct(orig, [a, b, c, d, e, f, g], new.target) : native(a, b, c, d, e, f, g, l0(a), l1(b), l2(c), l3(d), l4(e), l5(f), l6(g), ok()); }; break;
    default: throw new Error(`more than ${MAX_PARAMS} parameters`);
  }
  Object.defineProperty(w, 'name', { value: orig.name });
  Object.defineProperty(w, 'length', { value: orig.length });
  // What else a program sees of a function: its text (to run it in a worker, say), and what was attached to it.
  w.prototype = orig.prototype;
  Object.defineProperty(w, 'toString', { value: () => Function.prototype.toString.call(orig), writable: true });
  for (const key of Reflect.ownKeys(orig)) {
    if (['length', 'name', 'prototype', 'arguments', 'caller', 'toString'].includes(key)) continue;
    const { enumerable } = Object.getOwnPropertyDescriptor(orig, key);
    Object.defineProperty(w, key, { enumerable, get: () => orig[key], set: (v) => { orig[key] = v; } });
  }
  return w;
}

// The parameters of a contract: [count, which have their .length read, Math functions used].
function shape(contract) {
  const a = contract.adapter || {};
  const params = contract.params || [];
  const reads = new Set(a.length_read || []);
  return [params.length, params.map((p) => reads.has(p.name)), a.guards || []];
}

// Whether `lib` was built from the kernel that is here now (a pull may bring a new one). build.js puts what it built
// it from at the end of the stamp: comparing that takes no time, unlike loading `crypto` for a hash.
function current(lib, k) {
  let sources;
  try {
    sources = Buffer.concat([k.source, 'glue.s'].map((name) => fs.readFileSync(path.join(HERE, k.dir, name))));
  } catch (e) {
    return true; // deployed without the assembly: nothing to compare
  }
  try {
    const stamp = fs.readFileSync(`${lib}.stamp`);
    return stamp.subarray(stamp.indexOf('\n') + 1).equals(sources);
  } catch (e) {
    return false;
  }
}

// A module constant now, read the way the hook gives; undefined if there is none of that name any more.
function valueOf(read) {
  try {
    return read();
  } catch (e) {
    return undefined;
  }
}

function installOne(mod, k, consts) {
  const fn = k.function;
  const contract = JSON.parse(fs.readFileSync(path.join(HERE, k.dir, 'contract.json'), 'utf8'));
  const a = contract.adapter || {};
  const name = a.qualname;
  const orig = mod.exports ? mod.exports[name] : undefined;
  if (typeof orig !== 'function') return { state: 'missing' };
  if (Function.prototype.toString.call(orig) !== a.text) return { state: 'source changed since it was verified: kept JavaScript' };
  const edited = Object.entries(a.const_values || {}).filter(([n, v]) => !Object.is(valueOf(consts[n]), Number(v)))
    .map(([n]) => n);
  if (edited.length) return { state: `constants changed since it was verified: ${edited.join(', ')}: kept JavaScript` };
  let lacking = missing(k.target);
  if (lacking.length && !(machine()[1] === 'macos' && !features)) return { state: 'unsupported-cpu', missing: lacking };
  const lib = path.join(BUILD, `${k.ext}.node`);
  if (!fs.existsSync(lib)) return { state: 'not built', ext: k.ext };
  if (!current(lib, k)) return { state: 'out of date (run node bfa_native/build.js)', ext: k.ext };
  const guards = a.guards || [];
  const changed = guards.filter((g) => !builtinMath(g));
  if (changed.length) return { state: `Math functions redefined: ${changed.join(', ')}` };
  const m = { exports: {} };
  try {
    process.dlopen(m, lib);
  } catch (e) {
    return { state: `load failed: ${e.message}`, ext: k.ext };
  }
  lacking = missing(k.target, m.exports);
  if (lacking.length) return { state: 'unsupported-cpu', missing: lacking };
  let native;
  try {
    const [n, lengths, names] = shape(contract);
    native = wrapNative(m.exports.bind(orig), orig, n, lengths, names);
    mod.exports[name] = native;
  } catch (e) {
    return { state: `not bound: ${e.message}`, ext: k.ext };
  }
  if (mod.exports[name] !== native) return { state: 'exports are read-only: kept JavaScript' };
  glues[fn] = m.exports;
  return { state: 'native', ext: k.ext };
}

// Replace the ported functions `filename` exports. Called by the hook block
// at the end of each ported module.
function install(mod, filename, consts) {
  if (process.env.BFA_DISABLE === '1') return;
  try {
    const rel = path.relative(ROOT, filename).split(path.sep).join('/');
    const kernels = manifest().filter((k) => k.file === rel);
    if (!kernels.length) return;
    let main = true;
    try {
      main = require('worker_threads').isMainThread;
    } catch (e) {
      main = true;
    }
    for (const k of kernels) {
      if (!main) {
        state[k.function] = { state: 'worker thread: kept JavaScript' };
        continue;
      }
      try {
        state[k.function] = installOne(mod, k, consts || {});
      } catch (e) {
        state[k.function] = { state: `not installed: ${e.message}` };
      }
    }
  } catch (e) {
    // the original functions stay
  }
}

// {function id: {state, calls, fallbacks}} for every kernel installed or tried so far.
function status() {
  const out = {};
  for (const [fn, st] of Object.entries(state)) {
    const d = { ...st };
    if (glues[fn] && st.state === 'native') {
      const [calls, fallbacks] = glues[fn].stats();
      d.calls = calls;
      d.fallbacks = fallbacks;
    }
    out[fn] = d;
  }
  return out;
}

module.exports = { install, status, wrapNative, shape };
