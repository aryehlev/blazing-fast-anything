'use strict';
// BlazinglyFastAnything runner for JavaScript (Node.js).
//
// The JavaScript adapter (bfa_adapter.py) starts this with `node runner.js`.
// Requests and responses are JSON lines on the file descriptors named by
// BFA_RUNNER_FDS ("<read fd>,<write fd>"); whatever user code prints goes to
// stdout/stderr and never mixes with the protocol. Values: numbers are
// {"f": "<16 hex digits, big-endian bits>"} (integers of the engine may also
// come as JSON numbers or {"i": "<decimal>"}), byte strings {"b": hex} /
// {"ba": hex}, lists are arrays. Each parameter is decoded as the
// representation its JSDoc type names: number, boolean, Float64Array,
// Int32Array, Uint8Array or Array (of numbers).
//
// Profiling and capturing run the workload in a child `node` process that
// preloads this file (BFA_RUNNER_PRELOAD): it wraps the functions exported by
// the project's own modules as they are loaded, times them (self and total)
// or samples their arguments, and writes the result when the process exits.

const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const Module = require('module');

const EXACT = 2 ** 53;
const SKIP_DIRS = new Set(['node_modules', '.git', '.bfa', 'bfa_native']);

// ------------------------------------------------------------------ values
function f2hex(x) {
  const b = Buffer.alloc(8);
  b.writeDoubleBE(x);
  return b.toString('hex');
}

function hex2f(h) {
  return Buffer.from(h, 'hex').readDoubleBE(0);
}

function decNum(j) {
  if (typeof j === 'number') return j;
  if (j && typeof j === 'object') {
    if ('f' in j) return hex2f(j.f);
    if ('i' in j) return Number(BigInt(j.i));
  }
  if (typeof j === 'boolean') return j ? 1 : 0;
  throw new Error(`cannot decode a number from ${JSON.stringify(j).slice(0, 80)}`);
}

function decBytes(j) {
  if (j && typeof j === 'object' && !Array.isArray(j)) {
    if ('b' in j) return Uint8Array.from(Buffer.from(j.b, 'hex'));
    if ('ba' in j) return Uint8Array.from(Buffer.from(j.ba, 'hex'));
  }
  if (Array.isArray(j)) return Uint8Array.from(j.map(decNum));
  throw new Error(`cannot decode bytes from ${JSON.stringify(j).slice(0, 80)}`);
}

function dec(j, rep) {
  switch (rep) {
    case 'number': return decNum(j);
    case 'boolean': return Boolean(j);
    case 'Float64Array': return Float64Array.from(j.map(decNum));
    case 'Int32Array': return Int32Array.from(j.map(decNum));
    case 'Uint8Array': return decBytes(j);
    case 'Array': return j.map(decNum);
    default: return decAny(j);
  }
}

function decAny(j) {
  if (j === null || typeof j === 'boolean' || typeof j === 'string' || typeof j === 'number') return j;
  if (Array.isArray(j)) return j.map(decAny);
  if ('f' in j || 'i' in j) return decNum(j);
  if ('b' in j || 'ba' in j) return decBytes(j);
  if ('t' in j) return j.t.map(decAny);
  throw new Error(`cannot decode ${JSON.stringify(j).slice(0, 80)}`);
}

function enc(v) {
  if (v === undefined || v === null) return null;
  if (typeof v === 'boolean' || typeof v === 'string') return v;
  if (typeof v === 'number') return { f: f2hex(v) };
  if (typeof v === 'bigint') return { i: v.toString() };
  if (v instanceof Uint8Array && !(v instanceof Uint8ClampedArray)) return { b: Buffer.from(v.buffer, v.byteOffset, v.byteLength).toString('hex') };
  if (v instanceof Int32Array) return Array.from(v);
  if (v instanceof Float64Array) return Array.from(v, (x) => ({ f: f2hex(x) }));
  if (Array.isArray(v)) return v.map(enc);
  return { r: safeString(v), ty: (v && v.constructor && v.constructor.name) || typeof v };
}

function safeString(v) {
  try {
    return String(v).slice(0, 200);
  } catch (e) {
    return '?';
  }
}

// An argument as the declared representation, for a captured call (null: not representable).
function accepts(v, rep) {
  switch (rep) {
    case 'number': return typeof v === 'number';
    case 'boolean': return typeof v === 'boolean';
    case 'Float64Array': return v instanceof Float64Array;
    case 'Int32Array': return v instanceof Int32Array;
    case 'Uint8Array': return v instanceof Uint8Array;
    case 'Array': return Array.isArray(v) && v.every((x) => typeof x === 'number');
    default: return false;
  }
}

function encAs(v, rep) {
  if (!accepts(v, rep)) return null;
  switch (rep) {
    case 'number': return { f: f2hex(v) };
    case 'boolean': return v;
    case 'Float64Array': return Array.from(v, (x) => ({ f: f2hex(x) }));
    case 'Int32Array': return Array.from(v);
    case 'Uint8Array': return { b: Buffer.from(v.buffer, v.byteOffset, v.byteLength).toString('hex') };
    case 'Array': return v.map((x) => ({ f: f2hex(x) }));
    default: return null;
  }
}

// The exact bytes of an accepted argument, for the distinct-call hash.
function argBytes(v, rep) {
  if (ArrayBuffer.isView(v)) return Buffer.from(v.buffer, v.byteOffset, v.byteLength);
  if (rep === 'Array') return Buffer.from(Float64Array.from(v).buffer);
  if (typeof v === 'number') return Buffer.from(Float64Array.of(v).buffer);
  return Buffer.from(String(v));
}

function sizeOf(v) {
  return v && typeof v === 'object' && typeof v.length === 'number' ? v.length : 1;
}

function errorName(e) {
  if (e && typeof e === 'object' && e.constructor && typeof e.constructor.name === 'string') return e.constructor.name;
  return typeof e;
}

// ------------------------------------------------------------------ functions
let ROOT = process.cwd();

function absFile(file) {
  return path.resolve(ROOT, file);
}

function load(file) {
  return require(absFile(file));
}

function exported(spec) {
  const fn = load(spec.file)[spec.export];
  if (typeof fn !== 'function') throw new Error(`${spec.file} does not export a function named ${spec.export}`);
  return fn;
}

// The port's own wrapper (the code a port ships), so the lab runs kernels exactly as installed.
const port = require('./port/bfa_native.js');
const libraries = new Map();   // lib path -> module object of the addon
const natives = new Map();     // fn id + lib -> [function, glue]

function nativeFn(spec, impl) {
  const key = `${spec.function}\0${impl.lib}`;
  if (!natives.has(key)) {
    const orig = exported(spec);
    const guards = spec.guards || [];
    for (const g of guards) {
      if (typeof Math[g] !== 'function' || Function.prototype.toString.call(Math[g]) !== `function ${g}() { [native code] }`) {
        throw new Error(`Math.${g} is not the built-in function`);
      }
    }
    let glue = libraries.get(impl.lib);
    if (!glue) {
      const m = { exports: {} };
      process.dlopen(m, impl.lib);
      glue = m.exports;
      libraries.set(impl.lib, glue);
    }
    const fn = port.wrapNative(glue.bind(orig), orig, spec.reprs.length, spec.length_read, guards);
    natives.set(key, [fn, glue]);
  }
  return natives.get(key);
}

function implementation(spec, impl) {
  if (!impl || impl.kind === 'reference' || impl.kind === 'current') return [exported(spec), null];
  if (impl.kind === 'native') return nativeFn(spec, impl);
  throw new Error(`unknown implementation ${impl.kind}`);
}

function runOne(fn, args) {
  const rec = { ret: null, mut: [], error: null, fallback: false };
  try {
    rec.ret = enc(fn(...args));
  } catch (e) {
    rec.error = errorName(e);
  }
  return rec;
}

// ------------------------------------------------------------------ kernels
const corpora = new Map();
const caseSets = new Map();

function decodeCase(spec, c) {
  return c.map((a, i) => dec(a, spec.reprs[i]));
}

const methods = {
  hello() {
    return { runtime: 'node', version: process.versions.node, napi: process.versions.napi, arch: process.arch };
  },

  load_corpus(p) {
    corpora.set(p.id, { spec: p.spec, cases: p.cases });
    return { cases: p.cases.length };
  },

  drop(p) {
    corpora.delete(p.id);
    caseSets.delete(p.id);
    return {};
  },

  execute(p, item) {
    const { spec, cases } = corpora.get(p.id);
    const [fn, glue] = implementation(spec, p.impl);
    const mut = spec.mut || [];
    for (let i = p.start || 0; i < cases.length; i++) {
      const args = decodeCase(spec, cases[i]);
      const before = glue ? glue.stats()[1] : 0;
      const rec = runOne(fn, args);
      rec.mut = mut.map((k) => enc(args[k]));
      if (glue) rec.fallback = glue.stats()[1] > before;
      item(rec);
    }
    return {};
  },

  bench(p) {
    const { spec, cases } = corpora.get(p.id);
    const [fn] = implementation(spec, p.impl);
    const mut = spec.mut || [];
    const inner = p.inner || 1;
    const decoded = cases.map((c) => decodeCase(spec, c));
    const call = (args) => {
      try {
        fn(...args);
      } catch (e) {
        // the outcome was checked elsewhere
      }
    };
    // one untimed pass: the JIT compiles the function as a steady-state program would
    for (let i = 0; i < cases.length; i++) call(mut.length ? decodeCase(spec, cases[i]) : decoded[i]);
    let total = 0n;
    if (mut.length === 0) {
      const t0 = process.hrtime.bigint();
      for (let r = 0; r < inner; r++) for (const a of decoded) call(a);
      total = process.hrtime.bigint() - t0;
    } else {
      for (let r = 0; r < inner; r++) {
        for (let i = 0; i < cases.length; i++) {
          const args = decoded[i].map((x, k) => (mut.includes(k) ? x.slice() : x));
          const t0 = process.hrtime.bigint();
          call(args);
          total += process.hrtime.bigint() - t0;
        }
      }
    }
    return { ns: Number(total) };
  },

  // ---------------------------------------------------------------- replay
  load_cases(p) {
    caseSets.set(p.id, p.cases);
    return { cases: p.cases.length };
  },

  run_cases(p, item) {
    const spec = p.spec;
    const cases = caseSets.get(p.id);
    const kind = (p.impl || {}).kind || 'current';
    let fn;
    if (kind === 'current') fn = exported(spec);
    else if (kind === 'source') fn = withSource(spec, p.impl);
    else throw new Error(`unknown replay implementation ${kind}`);
    const end = Math.min(p.end == null ? cases.length : p.end, cases.length);
    for (let i = p.start || 0; i < end; i++) {
      const args = decodeCase(spec, cases[i]);
      const rec = runOne(fn, args);
      rec.mut = args.map(enc);
      item(rec);
    }
    return { native: (nativeStatus().kernels || {})[spec.function] || null };
  },

  native_status() {
    return nativeStatus();
  },

  profile(p) {
    return runWorkload(p.run, { mode: 'profile' });
  },

  capture(p) {
    return runWorkload(p.run, { mode: 'capture', specs: p.specs || {}, limit: p.limit || 160,
                                maxElems: p.max_elems || 65536, seed: p.seed || 0 });
  },
};

// A variant of the function (a planted bug, say): the module's source with
// the function's lines replaced, compiled as a fresh module beside the original.
function withSource(spec, imp) {
  const file = absFile(spec.file);
  const lines = fs.readFileSync(file, 'utf8').split('\n');
  // The variant is plain JavaScript: a port's hook block (if any) is left out.
  const rest = lines.slice(spec.end_line).join('\n')
    .replace(/\n?\/\/ --- bfa:native [^\n]*\n[\s\S]*?\/\/ --- end bfa:native ---\n?/g, '\n');
  const src = lines.slice(0, spec.line - 1).join('\n') + '\n' + imp.source.replace(/\n$/, '') + '\n' + rest;
  const m = new Module(file, module);
  m.filename = file;
  m.paths = Module._nodeModulePaths(path.dirname(file));
  m._compile(src, file);
  const fn = m.exports[spec.export];
  if (typeof fn !== 'function') throw new Error(`the variant does not export ${spec.export}`);
  return fn;
}

function nativeStatus() {
  const rt = path.join(ROOT, 'bfa_native', 'bfa_native.js');
  if (!fs.existsSync(rt)) return { present: false, kernels: {} };
  const cached = require.cache[rt];
  if (cached && cached.exports && typeof cached.exports.status === 'function') {
    return { present: true, imported: true, kernels: cached.exports.status() };
  }
  return { present: true, imported: false, kernels: {} };
}

// ------------------------------------------------------------------ workloads
// `node [flags] script.js args`: the flags, the script and its arguments.
function workloadArgv(run) {
  const argv = (run || []).slice();
  if (!argv.length) throw new Error('no workload command');
  const exe = path.basename(argv[0]).replace(/\.exe$/i, '');
  if (exe !== 'node' && exe !== 'nodejs') {
    throw new Error(`the workload must be a \`node script.js\` command to profile it (got ${argv[0]})`);
  }
  argv.shift();
  const flags = [];
  while (argv.length && argv[0].startsWith('-')) {
    const a = argv.shift();
    if (a === '-e' || a === '--eval' || a === '-p' || a === '--print') throw new Error('cannot profile `node -e`');
    flags.push(a);
    if (['-r', '--require', '--import', '--loader', '--experimental-loader', '--conditions', '-C'].includes(a)) flags.push(argv.shift());
  }
  if (!argv.length) throw new Error('no script in the workload command');
  return { flags, script: argv[0], args: argv.slice(1) };
}

function runWorkload(run, spec) {
  const { flags, script, args } = workloadArgv(run);
  const os = require('os');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'bfa-js-'));
  const specFile = path.join(dir, 'spec.json');
  const outFile = path.join(dir, 'out.json');
  fs.writeFileSync(specFile, JSON.stringify({ ...spec, root: ROOT, out: outFile, entry: path.resolve(ROOT, script) }));
  const env = { ...process.env, BFA_RUNNER_PRELOAD: specFile };
  delete env.BFA_RUNNER_FDS;
  const { spawnSync } = require('child_process');
  const r = spawnSync(process.execPath, [...flags, '--require', __filename, script, ...args],
    { cwd: ROOT, env, stdio: ['ignore', 'ignore', 'pipe'], maxBuffer: 64 << 20 });
  try {
    if (!fs.existsSync(outFile)) {
      const err = (r.stderr || '').toString().slice(-2000);
      throw new Error(`the workload failed (exit ${r.status}${r.signal ? `, ${r.signal}` : ''}): ${err}`);
    }
    const out = JSON.parse(fs.readFileSync(outFile, 'utf8'));
    if (r.status !== 0) out.exit = r.status;
    return out;
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

function projectFile(root, file) {
  if (!file || !file.startsWith(root + path.sep)) return false;
  const rel = path.relative(root, file);
  if (rel.split(path.sep).slice(0, -1).some((d) => SKIP_DIRS.has(d))) return false;
  return /\.(c?js)$/.test(file);
}

function moduleId(root, file) {
  return path.relative(root, file).replace(/\.(c?js)$/, '').split(path.sep).join('.');
}

// In the workload process: wrap the project's exported functions.
function preload() {
  const spec = JSON.parse(fs.readFileSync(process.env.BFA_RUNNER_PRELOAD, 'utf8'));
  delete process.env.BFA_RUNNER_PRELOAD;
  const root = spec.root;
  const hr = process.hrtime.bigint;
  const t0 = hr();
  const stats = new Map();
  const stack = [];
  const done = new Set();
  // capture state
  let seed = (spec.seed >>> 0) || 1;
  const rand = () => {
    seed ^= seed << 13; seed >>>= 0;
    seed ^= seed >>> 17;
    seed ^= seed << 5; seed >>>= 0;
    return seed / 4294967296;
  };
  const samples = {}, seen = {}, skipped = {}, distinct = {};
  for (const f of Object.keys(spec.specs || {})) {
    samples[f] = []; seen[f] = 0; skipped[f] = 0; distinct[f] = new Set();
  }

  // Every accepted call is counted and hashed; only a call that takes a
  // reservoir slot is encoded. Encoding every call of a hot function with
  // large arrays costs far more than the workload, and keeping each encoding
  // as a set key held gigabytes.
  function sample(id, args) {
    const s = spec.specs[id];
    if (args.length < s.reprs.length || args.slice(0, s.reprs.length).reduce((n, a) => n + sizeOf(a), 0) > spec.maxElems ||
        !s.reprs.every((rep, i) => accepts(args[i], rep))) {
      skipped[id]++;
      return;
    }
    seen[id]++;
    if (distinct[id].size < 100000) {
      const h = crypto.createHash('sha1');
      s.reprs.forEach((rep, i) => {
        const b = argBytes(args[i], rep);
        h.update(`${rep}:${b.length}:`);
        h.update(b);
      });
      distinct[id].add(h.digest('base64'));
    }
    let j = samples[id].length;
    if (j >= spec.limit) {
      j = Math.floor(rand() * seen[id]);
      if (j >= spec.limit) return;
    }
    samples[id][j] = s.reprs.map((rep, i) => encAs(args[i], rep));
  }

  function wrap(id, orig, file, name) {
    const st = { calls: 0, self: 0n, total: 0n, depth: 0, callers: new Set(), file, name };
    stats.set(id, st);
    const capturing = spec.mode === 'capture' && spec.specs[id];
    const w = function (...args) {
      st.calls++;
      if (capturing) sample(id, args);
      if (stack.length) st.callers.add(stack[stack.length - 1].id);
      const frame = { id, child: 0n };
      stack.push(frame);
      st.depth++;
      const start = hr();
      try {
        return new.target ? Reflect.construct(orig, args, new.target) : orig.apply(this, args);
      } finally {
        const el = hr() - start;
        stack.pop();
        st.depth--;
        st.self += el - frame.child;
        if (st.depth === 0) st.total += el;
        if (stack.length) stack[stack.length - 1].child += el;
      }
    };
    Object.defineProperty(w, 'length', { value: orig.length });
    Object.defineProperty(w, 'name', { value: orig.name });
    return w;
  }

  function wrapModule(file, exp) {
    if (done.has(file)) return;
    done.add(file);
    if (!exp || (typeof exp !== 'object' && typeof exp !== 'function') || file === spec.entry) return;
    const mod = moduleId(root, file);
    for (const name of Object.keys(exp)) {
      let d;
      try {
        d = Object.getOwnPropertyDescriptor(exp, name);
      } catch (e) {
        continue;
      }
      if (!d || !('value' in d) || typeof d.value !== 'function' || !d.writable) continue;
      if (/^class[\s{]/.test(Function.prototype.toString.call(d.value))) continue;
      try {
        exp[name] = wrap(`${mod}.${name}`, d.value, path.relative(root, file).split(path.sep).join('/'), name);
      } catch (e) {
        // frozen exports stay as they are
      }
    }
  }

  const origLoad = Module._load;
  Module._load = function (request, parent, isMain) {
    const exp = origLoad.apply(this, arguments);
    try {
      const file = Module._resolveFilename(request, parent, isMain);
      if (projectFile(root, file)) wrapModule(file, exp);
    } catch (e) {
      // not a file module
    }
    return exp;
  };

  process.on('exit', () => {
    const wall = Number(hr() - t0) / 1e9;
    let out;
    if (spec.mode === 'profile') {
      let profiled = 0;
      for (const st of stats.values()) profiled += Number(st.self) / 1e9;
      const functions = [];
      for (const [id, st] of stats) {
        if (!st.calls) continue;
        const self = Number(st.self) / 1e9, total = Number(st.total) / 1e9;
        const base = path.basename(st.file);
        functions.push({
          function: id, file: st.file, name: st.name, line: 0, calls: st.calls, self, total,
          self_frac: wall > 0 ? Math.min(1, self / wall) : 0, cum_frac: wall > 0 ? Math.min(1, total / wall) : 0,
          portable: !/\.(test|spec)\.c?js$/.test(base) && !st.file.split('/').some((d) => d === 'test' || d === 'tests' || d === '__tests__'),
          callers: [...st.callers].sort().slice(0, 8),
        });
      }
      functions.sort((a, b) => b.self - a.self);
      out = { wall_s: wall, profiled_s: profiled, functions };
    } else {
      const d = {};
      for (const f of Object.keys(distinct)) d[f] = distinct[f].size;
      out = { samples, calls: seen, skipped, distinct: d };
    }
    fs.writeFileSync(spec.out, JSON.stringify(out));
  });
}

// ------------------------------------------------------------------ serve
function serve() {
  const [rfd, wfd] = process.env.BFA_RUNNER_FDS.split(',').map(Number);
  delete process.env.BFA_RUNNER_FDS;
  ROOT = process.cwd();
  const write = (msg) => {
    const data = Buffer.from(JSON.stringify(msg) + '\n');
    let off = 0;
    while (off < data.length) {
      try {
        off += fs.writeSync(wfd, data, off, data.length - off);
      } catch (e) {
        if (e.code !== 'EAGAIN') throw e;
      }
    }
  };
  const chunk = Buffer.alloc(1 << 16);
  let pending = '';
  for (;;) {
    let n;
    try {
      n = fs.readSync(rfd, chunk, 0, chunk.length, null);
    } catch (e) {
      if (e.code === 'EAGAIN') continue;
      if (e.code === 'EOF') break;
      throw e;
    }
    if (n === 0) break;
    pending += chunk.toString('utf8', 0, n);
    let nl;
    while ((nl = pending.indexOf('\n')) >= 0) {
      const line = pending.slice(0, nl);
      pending = pending.slice(nl + 1);
      if (!line.trim()) continue;
      const req = JSON.parse(line);
      const rid = req.id;
      try {
        const m = methods[req.method];
        if (!m) throw new Error(`unknown method ${req.method}`);
        const result = m(req.params || {}, (it) => write({ id: rid, item: it }));
        write({ id: rid, result });
      } catch (e) {
        write({ id: rid, error: `${errorName(e)}: ${e && e.message ? e.message : String(e)}`.slice(0, 2000) });
      }
    }
  }
  process.exit(0);
}

if (process.env.BFA_RUNNER_PRELOAD) preload();
else if (require.main === module) serve();
