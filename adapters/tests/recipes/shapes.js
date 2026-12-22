// Functions whose names begin with ok must get an edit, those with no must not; the output stays the same.
"use strict";
const util = require("node:util");

function key(v) { return typeof v === "string" ? v.toLowerCase() : v; }

function okIncludes(values) {
  const keys = [];
  const output = [];
  for (const value of values) {
    if (keys.includes(value)) continue;
    keys.push(value);
    output.push(value);
  }
  return output;
}

function okIndexOf(values) {
  let seen = []; // every value once
  for (let i = 0; i < values.length; i++) {
    const v = values[i];
    if (seen.indexOf(v) === -1) {
      seen.push(v);
    }
  }
  return seen;
}

function okIndexOfForms(values) {
  const seen = [], twice = [];
  for (const v of values) {
    if (seen.indexOf(v) >= 0) twice.push(v);
    if (-1 !== seen.indexOf(v) && seen.length > 2) twice.push(1);
    if (!~seen.indexOf(v)) seen.push(v);
    else if (~seen.indexOf(v)) twice.push(2);
  }
  return [seen, twice];
}

const okSome = (values) => {
  const seen = []
  for (const v of values)
    if (!seen.some((x) => x === v)) seen.push(v)
  return seen
}

function okFlag(values) {
  const seen = [];
  for (const v of values) {
    let found = false;
    for (const s of seen) {
      if (v === s) {
        found = true;
        break;
      }
    }
    if (!found) seen.push(v);
  }
  return seen;
}

function okIndexLoop(values) {
  var seen = [], dup;
  for (var i = 0; i < values.length; i++) {
    dup = 0;
    for (let j = 0; j < seen.length; j++) if (seen[j] === values[i]) { dup = 1; break; }
    if (!dup) seen.push(values[i]);
  }
  return seen;
}

function okLabel(values) {
  const seen = [];
  outer: for (const v of values) {
    for (const s of seen) {
      if (s === v) {
        continue outer;
      }
    }
    seen.push(v);
  }
  return seen;
}

function okReturn(values) {
  const seen = [];
  for (const v of values) {
    for (const s of seen) if (s === v) return [seen.length, v];
    seen.push(v);
  }
  return seen;
}

function okCallback(values) {
  const seen = [];
  values.forEach(function (v) {
    if (!seen.includes(v)) seen.push(v);
  });
  return seen;
}

function okExpression(values) {
  const seen = [];
  values.forEach((v) => seen.indexOf(v) >= 0 || seen.push(v));
  return seen;
}

function okComputed(values) {
  const seen = [], out = [];
  for (const v of values) {
    if (!seen.includes(key(v))) {
      seen.push(key(v));
      out.push(v);
    }
  }
  return out;
}

function okReads(values) {
  const seen = [];
  let total = 0;
  for (const v of values) {
    if (seen.includes(v)) continue;
    seen.push(v);
    total += seen.length;
    if (seen[0] !== seen.at(-1) && seen.length > 6) return [total, seen.join("|", 1).length];
  }
  seen.reverse();
  return seen;
}

function okEachGroup(groups) {
  const all = [];
  for (const group of groups) {
    const seen = [];
    for (const v of group) if (!seen.includes(v)) seen.push(v);
    all.push(seen);
  }
  return all;
}

function okFixed(a, b) {
  return a.filter((x) => b.includes(x));
}

function okFixedIndexOf(a, b) {
  let n = 0;
  for (const x of a) {
    if (b.indexOf(x) !== -1) n++;
  }
  return n;
}

const okFixedArrow = (a, b) => a.filter((x) => !b.includes(x));

function okFixedOwn(entries) {
  const numbers = Object.values(entries).filter((v) => typeof v === "number");
  return Object.entries(entries)
    .filter(([k, _]) => numbers.indexOf(+k) === -1)
    .map(([_, v]) => v);
}

function okFormat(cents) {
  const out = [];
  for (const c of cents) out.push(new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }).format(c / 100));
  return out;
}

function okPattern(words) {
  return words.filter((w) => new RegExp("^[a-m]+$", "i").test(w));
}

function okPatternNamed(words) {
  let n = 0;
  for (const w of words) {
    const vowel = new RegExp("[aeiou]");
    if (vowel.test(w)) n++;
  }
  return n;
}

function noPop(values) {
  const seen = [];
  for (const v of values) {
    if (!seen.includes(v)) seen.push(v);
    if (seen.length > 3) seen.shift();
  }
  return seen;
}

function noAlias(values) {
  const seen = [];
  const other = seen;
  for (const v of values) {
    if (!seen.includes(v)) seen.push(v);
    if (other.length === 3) other.pop();
  }
  return seen;
}

function clear(list) { if (list.length > 4) list.length = 0; }

function noEscape(values) {
  const seen = [];
  for (const v of values) {
    if (!seen.includes(v)) seen.push(v);
    clear(seen);
  }
  return seen;
}

function noHoisted(values) {
  const seen = [];
  for (const v of values) {
    if (!seen.includes(v)) seen.push(v);
    shorten();
  }
  return seen;
  function shorten() { if (seen.length > 2) seen.pop(); }
}

function noLength(values) {
  const seen = [];
  for (const v of values) {
    if (!seen.includes(v)) seen.push(v);
    if (seen.length > 2) seen.length = 1;
  }
  return seen;
}

function noNewList(values) {
  let seen = [];
  for (const v of values) {
    if (!seen.includes(v)) seen.push(v);
    if (v === null) seen = [];
  }
  return seen;
}

function noTwoKinds(values) {
  const seen = [];
  for (const v of values) {
    if (seen.includes(v) && seen.indexOf(v) >= 0) continue;
    seen.push(v);
  }
  return seen;
}

function noLoose(values) {
  const seen = [];
  for (const v of values) if (!seen.some((x) => x == v)) seen.push(v);
  return seen;
}

function noSpread(groups) {
  const seen = [];
  for (const g of groups) if (!seen.includes(g[0])) seen.push(...g);
  return seen;
}

function noOnce(values) {
  const seen = [];
  seen.push(values[0]);
  return seen.includes(values[1]);
}

function noShadow(values) {
  const seen = [];
  for (const v of values) {
    if (!seen.includes(v)) seen.push(v);
    for (const seen of [[1]]) seen.pop();
  }
  return seen;
}

function noFixedChanged(a, b) {
  let n = 0;
  for (const x of a) {
    if (b.includes(x)) n++;
    else b.push(x);
  }
  return n;
}

function noFixedCall(a, b) {
  const next = () => b.pop();
  return a.filter((x) => { next(); return b.includes(x); });
}

function noFixedOnce(a, b) {
  if (b.includes(a[0])) return 1;
  for (const x of a.filter((y) => b.length > 2 && y).concat(b.includes(a[1]))) return x;
}

function noGlobalPattern(words) {
  const out = [];
  for (const w of words) {
    const p = new RegExp("a", "g");
    out.push(p.test(w), p.lastIndex);
  }
  return out;
}

function noLater(values) {
  const seen = [], later = [];
  for (const v of values) {
    later.push(() => seen.push(v));
    if (!seen.includes(v)) seen.push(v);
    if (later.length === 3) later[0]();
  }
  return seen;
}

const o = { a: 1 };
const sparse = [1, , 3, undefined];
const values = [1, "1", NaN, 2, NaN, -0, 0, undefined, null, o, o, "a", "A", "a", 1.5, 1.5, 1n, 1n, true, 1, undefined, "b", null];
const show = (f, ...args) => {
  let r;
  try { r = f(...args); } catch (e) { r = String(e); }
  console.log(f.name.slice(2), util.inspect(r, { depth: 5, breakLength: 200 }));
};
for (const f of [okIncludes, okIndexOf, okIndexOfForms, okSome, okFlag, okIndexLoop, okLabel, okReturn, okCallback, okExpression, okComputed, okReads,
  noPop, noAlias, noEscape, noHoisted, noLength, noNewList, noTwoKinds, noLoose, noOnce, noShadow, noLater]) {
  show(f, values);
  show(f, []);
  show(f, [3, 1, 2, 3, 1]);
}
for (const f of [okEachGroup, noSpread]) show(f, [values, [1, 1, 2], []]);
for (const f of [okFixed, okFixedIndexOf, okFixedArrow, noFixedChanged, noFixedCall, noFixedOnce]) {
  show(f, values, [NaN, 1, "a", undefined, -0]);
  show(f, [undefined, 1, 3], [...sparse]);
  show(f, [undefined, 1, 3], sparse);
  if (f.name.startsWith("ok")) {
    show(f, ["a", "ab", "c"], "xabx");
    show(f, ["a", 1], null);
    show(f, [], undefined);
    show(f, [1, 7], new Uint8Array([7, 8]));
  }
}
show(okFixedOwn, { A: 1, B: 2, 1: "A", 2: "B", C: "x", D: NaN, NaN: "D" });
show(okFormat, [1, 250, -3]);
for (const f of [okPattern, okPatternNamed, noGlobalPattern]) show(f, ["abc", "xyz", "Kilim", "a", ""]);
