//! Contract-driven input generation.
//!
//! The generator produces *source-level* values (what the reference accepts),
//! not ABI values: a `bigint` parameter will occasionally receive integers far
//! outside the i64 range, which exercises the adapter's fallback path.
//! Developer-approved domains (contract facts with `developer` provenance) are
//! always respected; everything else is fair game.

use crate::contract::{Contract, ParamDomain};
use crate::rng::Rng;
use crate::types::{Scalar, Ty};
use crate::value::Value;

pub type Case = Vec<Value>;

#[derive(Clone, Copy, Debug)]
pub enum Mode {
    /// Broad randomized coverage for differential testing.
    Random { max_len: usize },
    /// Realistic, well-behaved inputs of a fixed size for benchmarking.
    Bench { len: usize },
}

/// The lane corpus: every length up to this, and planted values at every
/// position of a sequence this long (two iterations of 8 lanes and a tail).
pub const LANE_MAX_LEN: usize = 33;
pub const LANE_LEN: usize = 19;

const SPECIAL_FLOATS: [f64; 12] = [0.0, -0.0, 1.0, -1.0, 0.5, f64::INFINITY, f64::NEG_INFINITY, f64::NAN, f64::MIN_POSITIVE, 5e-324, f64::MAX, -f64::MAX];

pub struct Generator<'a> {
    c: &'a Contract,
    pub rng: Rng,
}

fn int_bounds(s: Scalar, d: Option<&ParamDomain>) -> (Option<i128>, Option<i128>) {
    let (mut lo, mut hi) = match s.source_int_range() {
        Some((a, b)) => (Some(a), Some(b)),
        None => (None, None),
    };
    if let Some(d) = d {
        if let Some(m) = d.min {
            let m = m.as_i128_ceil();
            lo = Some(lo.map_or(m, |l| l.max(m)));
        }
        if let Some(m) = d.max {
            let m = m.as_i128_floor();
            hi = Some(hi.map_or(m, |h| h.min(m)));
        }
    }
    (lo, hi)
}

fn clamp_opt(v: i128, lo: Option<i128>, hi: Option<i128>) -> i128 {
    let v = lo.map_or(v, |l| v.max(l));
    hi.map_or(v, |h| v.min(h))
}

fn float_allowed(v: f64, d: Option<&ParamDomain>) -> bool {
    let Some(d) = d else { return true };
    if v.is_nan() {
        return d.allow_nan.unwrap_or(d.min.is_none() && d.max.is_none());
    }
    if v.is_infinite() && d.allow_inf == Some(false) {
        return false;
    }
    if let Some(m) = d.min {
        if v < m.as_f64() {
            return false;
        }
    }
    if let Some(m) = d.max {
        if v > m.as_f64() {
            return false;
        }
    }
    true
}

impl<'a> Generator<'a> {
    pub fn new(c: &'a Contract, seed: u64) -> Self {
        Generator { c, rng: Rng::new(seed) }
    }

    fn domain(&self, param: &str) -> Option<&'a ParamDomain> {
        self.c.param_domain(param)
    }

    pub fn int(&mut self, s: Scalar, d: Option<&ParamDomain>, typical: bool) -> i128 {
        let (lo, hi) = int_bounds(s, d);
        if let (Some(l), Some(h)) = (lo, hi) {
            if l > h {
                return l; // empty domain: configuration error, keep deterministic
            }
        }
        let r = &mut self.rng;
        let raw: i128 = if typical {
            r.range_i128(-1000, 1000)
        } else {
            match r.below(100) {
                0..=54 => r.range_i128(-100, 100),
                55..=74 => r.range_i128(-(1 << 31), 1 << 31),
                75..=86 => r.range_i128(-(1 << 62), 1 << 62),
                87..=94 => {
                    let edge = *r.pick(&[i64::MAX as i128, i64::MIN as i128, 0, -1, 1]);
                    edge - r.range_i128(-2, 2)
                }
                _ => {
                    // Beyond any fixed-width ABI: only legal for bigint.
                    let mag = r.range_i128(1i128 << 63, 1i128 << 100);
                    if r.chance(0.5) {
                        -mag
                    } else {
                        mag
                    }
                }
            }
        };
        let (l, h) = (lo, hi);
        if l.is_some() || h.is_some() {
            if let (Some(l), Some(h)) = (l, h) {
                // With a bounded domain, sample mostly uniformly inside it.
                if !typical && r_chance(&mut self.rng, 0.5) {
                    return self.rng.range_i128(l, h);
                }
                if typical && h - l < 4000 {
                    return self.rng.range_i128(l, h);
                }
            }
            return clamp_opt(raw, l, h);
        }
        raw
    }

    pub fn float(&mut self, d: Option<&ParamDomain>, typical: bool) -> f64 {
        let bounded = d.is_some_and(|d| d.min.is_some() && d.max.is_some());
        for _ in 0..64 {
            let v = if bounded {
                let d = d.unwrap();
                let (lo, hi) = (d.min.unwrap().as_f64(), d.max.unwrap().as_f64());
                match self.rng.below(10) {
                    0 if !typical => lo,
                    1 if !typical => hi,
                    _ => lo + (hi - lo) * self.rng.f64(),
                }
            } else if typical {
                (self.rng.f64() * 2.0 - 1.0) * 1000.0
            } else {
                match self.rng.below(100) {
                    0..=39 => (self.rng.f64() * 2.0 - 1.0) * 1000.0,
                    40..=59 => self.rng.f64() * 2.0 - 1.0,
                    60..=74 => {
                        let e = self.rng.range_i128(-300, 300) as i32;
                        let m = 1.0 + self.rng.f64();
                        let s = if self.rng.chance(0.5) { -1.0 } else { 1.0 };
                        s * m * 10f64.powi(e)
                    }
                    75..=86 => self.rng.range_i128(-50, 50) as f64,
                    _ => *self.rng.pick(&SPECIAL_FLOATS),
                }
            };
            if float_allowed(v, d) {
                return v;
            }
        }
        d.and_then(|d| d.min).map_or(0.0, |m| m.as_f64())
    }

    pub fn scalar(&mut self, s: Scalar, d: Option<&ParamDomain>, typical: bool) -> Value {
        match s {
            Scalar::Bool => Value::Bool(self.rng.chance(0.5)),
            Scalar::F64 => Value::Float(self.float(d, typical)),
            Scalar::F32 => Value::Float(self.float(d, typical) as f32 as f64),
            _ => Value::int(self.int(s, d, typical)),
        }
    }

    fn len_for(&mut self, d: Option<&ParamDomain>, mode: Mode) -> usize {
        let (min_l, max_l) = (d.and_then(|d| d.min_len).unwrap_or(0), d.and_then(|d| d.max_len).unwrap_or(usize::MAX));
        let n = match mode {
            Mode::Bench { len } => len,
            Mode::Random { max_len } => match self.rng.below(10) {
                0 => 0,
                1 => 1 + self.rng.below(4) as usize,
                2 => max_len,
                _ => self.rng.below(max_len as u64 + 1) as usize,
            },
        };
        n.clamp(min_l, max_l.max(min_l))
    }

    fn seq(&mut self, s: Scalar, d: Option<&ParamDomain>, n: usize, mode: Mode) -> Value {
        let typical = matches!(mode, Mode::Bench { .. });
        let pattern = if typical { 0 } else { self.rng.below(10) };
        let mut items: Vec<Value> = match pattern {
            8 => {
                let v = self.scalar(s, d, typical);
                vec![v; n]
            }
            9 => (0..n).map(|_| self.scalar(s, d, true)).collect(),
            _ => (0..n).map(|_| self.scalar(s, d, typical)).collect(),
        };
        if pattern == 7 && s.is_int() {
            items.sort_by_key(|v| v.as_i128().unwrap_or(0));
        }
        if s == Scalar::U8 {
            let bytes: Vec<u8> = items.iter().map(|v| v.as_i128().unwrap_or(0) as u8).collect();
            return Value::Bytes(bytes);
        }
        Value::List(items)
    }

    /// One input case.
    pub fn case(&mut self, mode: Mode) -> Case {
        let c = self.c;
        // Decide shared lengths: developer groups always; otherwise slices
        // usually share a length (most multi-sequence kernels need it).
        let mut lens: Vec<Option<usize>> = vec![None; c.params.len()];
        let share = c.equal_len.is_empty() && self.rng.chance(0.8);
        let mut shared: Option<usize> = None;
        for (i, p) in c.params.iter().enumerate() {
            if !p.ty.is_seq() {
                continue;
            }
            let d = self.domain(&p.name);
            if let Some(g) = c.equal_len.iter().position(|g| g.contains(&p.name)) {
                let first = c.equal_len[g][0].clone();
                let j = c.params.iter().position(|q| q.name == first).unwrap_or(i);
                lens[i] = lens[j].or_else(|| Some(self.len_for(d, mode)));
                if j != i && lens[j].is_none() {
                    lens[j] = lens[i];
                }
            } else if share || matches!(mode, Mode::Bench { .. }) {
                let n = *shared.get_or_insert_with(|| self.len_for(d, mode));
                lens[i] = Some(n);
            } else {
                lens[i] = Some(self.len_for(d, mode));
            }
        }
        c.params
            .iter()
            .enumerate()
            .map(|(i, p)| {
                let d = self.domain(&p.name);
                match p.ty {
                    Ty::Scalar(s) => self.scalar(s, d, matches!(mode, Mode::Bench { .. })),
                    Ty::Slice(s) | Ty::MutSlice(s) => {
                        let n = lens[i].unwrap_or(0);
                        self.seq(s, d, n, mode)
                    }
                }
            })
            .collect()
    }

    pub fn corpus(&mut self, n: usize, mode: Mode) -> Vec<Case> {
        (0..n).map(|_| self.case(mode)).collect()
    }

    /// Edge values for one scalar type, filtered by the developer domain.
    pub fn edge_scalars(&self, s: Scalar, d: Option<&ParamDomain>) -> Vec<Value> {
        match s {
            Scalar::Bool => vec![Value::Bool(false), Value::Bool(true)],
            Scalar::F64 | Scalar::F32 => SPECIAL_FLOATS
                .iter()
                .chain([0.1, -2.5, 1e-310, 3.0, 1e16, 2f64.powi(53) + 2.0].iter())
                .copied()
                .filter(|v| float_allowed(*v, d))
                .map(|v| Value::Float(if s == Scalar::F32 { v as f32 as f64 } else { v }))
                .collect(),
            _ => {
                let (lo, hi) = int_bounds(s, d);
                let mut cands: Vec<i128> = vec![
                    0,
                    1,
                    -1,
                    2,
                    -2,
                    3,
                    7,
                    8,
                    255,
                    256,
                    -256,
                    (1 << 31) - 1,
                    -(1 << 31),
                    1 << 31,
                    (1 << 32) + 1,
                    (1i128 << 53) + 1,
                    i64::MAX as i128,
                    i64::MIN as i128,
                    i64::MAX as i128 - 1,
                    i64::MIN as i128 + 1,
                    (1i128 << 32) - 1,
                    3037000499,
                    3037000500, // sqrt(i64::MAX) boundary
                ];
                if s == Scalar::BigInt {
                    cands.extend([1i128 << 63, -(1i128 << 63) - 1, 1i128 << 64, -(1i128 << 100)]);
                }
                if let Some(l) = lo {
                    cands.extend([l, l + 1]);
                }
                if let Some(h) = hi {
                    cands.extend([h, h - 1]);
                }
                let mut out: Vec<i128> = cands.into_iter().filter(|v| lo.is_none_or(|l| *v >= l) && hi.is_none_or(|h| *v <= h)).collect();
                out.sort();
                out.dedup();
                out.into_iter().map(Value::int).collect()
            }
        }
    }

    /// Deterministic edge-case corpus: a typical case, then each parameter
    /// swept through its edge values and boundary lengths.
    pub fn edge_corpus(&mut self, limit: usize) -> Vec<Case> {
        let c = self.c;
        let base = self.case(Mode::Random { max_len: 8 });
        let mut out: Vec<Case> = vec![base.clone()];
        const LENS: [usize; 22] = [0, 1, 2, 3, 4, 5, 7, 8, 9, 15, 16, 17, 31, 32, 33, 63, 64, 65, 127, 128, 129, 1000];
        for (i, p) in c.params.iter().enumerate() {
            let d = self.domain(&p.name);
            let edges = self.edge_scalars(p.ty.elem(), d);
            match p.ty {
                Ty::Scalar(_) => {
                    for e in edges {
                        let mut case = base.clone();
                        case[i] = e;
                        out.push(case);
                    }
                }
                Ty::Slice(s) | Ty::MutSlice(s) => {
                    let min_l = d.and_then(|d| d.min_len).unwrap_or(0);
                    let max_l = d.and_then(|d| d.max_len).unwrap_or(usize::MAX);
                    let group: Vec<usize> = self.len_partners(i);
                    for &n in LENS.iter().filter(|n| **n >= min_l && **n <= max_l) {
                        let mut case = base.clone();
                        for &j in &group {
                            let pd = self.domain(&c.params[j].name);
                            case[j] = self.seq(c.params[j].ty.elem(), pd, n, Mode::Random { max_len: n });
                        }
                        out.push(case);
                    }
                    // Uniform sequences of each edge value (overflow probes etc.)
                    for e in edges {
                        for n in [1usize, 3, 17, 64] {
                            if n < min_l || n > max_l {
                                continue;
                            }
                            let mut case = base.clone();
                            for &j in &group {
                                case[j] = if s == Scalar::U8 { Value::Bytes(vec![e.as_i128().unwrap_or(0) as u8; n]) } else { Value::List(vec![e.clone(); n]) };
                            }
                            out.push(case);
                        }
                    }
                }
            }
        }
        if out.len() > limit {
            // Keep a deterministic spread rather than a prefix.
            let step = out.len() as f64 / limit as f64;
            out = (0..limit).map(|k| out[(k as f64 * step) as usize].clone()).collect();
        }
        out
    }

    /// Vector lanes and tails: every sequence length `0..=LANE_MAX_LEN`, then
    /// each lane-sensitive special value (NaN, ±0.0, ±inf, extremes) at every
    /// position of a `LANE_LEN`-element sequence of ordinary values. A vector
    /// loop of up to 16 lanes, unrolled twice, meets every tail length and
    /// puts each position in a different lane; a value that one lane mishandles
    /// shows up in exactly the positions of that lane. Empty when the kernel
    /// takes no sequence.
    pub fn lane_corpus(&mut self, limit: usize) -> Vec<Case> {
        let c = self.c;
        let seqs: Vec<usize> = (0..c.params.len()).filter(|&i| c.params[i].ty.is_seq()).collect();
        if seqs.is_empty() {
            return vec![];
        }
        let mut groups: Vec<Vec<usize>> = vec![];
        for &i in &seqs {
            let g = self.len_partners(i);
            if !groups.contains(&g) {
                groups.push(g);
            }
        }
        // `group` at length n; Bench values are ordinary, so only the planted value is special
        let at = |gen: &mut Self, case: &mut Case, group: &[usize], n: usize, mode: Mode| -> bool {
            for &j in group {
                let d = gen.domain(&c.params[j].name);
                if d.and_then(|d| d.min_len).is_some_and(|m| n < m) || d.and_then(|d| d.max_len).is_some_and(|m| n > m) {
                    return false;
                }
                case[j] = gen.seq(c.params[j].ty.elem(), d, n, mode);
            }
            true
        };
        let mut lengths = vec![];
        for g in &groups {
            for n in 0..=LANE_MAX_LEN {
                let mut case = self.case(Mode::Random { max_len: 8 });
                if at(self, &mut case, g, n, Mode::Random { max_len: n }) {
                    lengths.push(case);
                }
            }
        }
        let mut planted = vec![];
        for &i in &seqs {
            let p = &c.params[i];
            let specials = self.lane_specials(p.ty.elem(), self.domain(&p.name));
            let group = self.len_partners(i);
            for v in specials {
                for pos in 0..LANE_LEN {
                    let mut case = self.case(Mode::Bench { len: LANE_LEN });
                    if !at(self, &mut case, &group, LANE_LEN, Mode::Bench { len: LANE_LEN }) {
                        break;
                    }
                    match &mut case[i] {
                        Value::List(items) => items[pos] = v.clone(),
                        Value::Bytes(b) => b[pos] = v.as_i128().unwrap_or(0) as u8,
                        _ => continue,
                    }
                    planted.push(case);
                }
            }
        }
        // Every length first; spread the planted values over what is left.
        let room = limit.saturating_sub(lengths.len());
        if planted.len() > room {
            let step = planted.len() as f64 / room.max(1) as f64;
            planted = (0..room).map(|k| planted[(k as f64 * step) as usize].clone()).collect();
        }
        lengths.truncate(limit);
        lengths.extend(planted);
        lengths
    }

    /// The edge values a vector lane can mishandle on its own: NaN (unordered
    /// in every comparison), signed zeros, infinities, extremes, a subnormal;
    /// for integers zero, -1 and the int64 limits (and one past them).
    fn lane_specials(&self, s: Scalar, d: Option<&ParamDomain>) -> Vec<Value> {
        let edges = self.edge_scalars(s, d);
        let keep = |v: &Value| match v {
            Value::Float(f) => f.is_nan() || f.is_infinite() || *f == 0.0 || f.abs() == f64::MAX || *f == 5e-324,
            _ => v.as_i128().is_some_and(|x| [0, -1, 255, i64::MAX as i128, i64::MIN as i128, 1i128 << 63].contains(&x)),
        };
        let picked: Vec<Value> = edges.iter().filter(|v| keep(v)).cloned().collect();
        if picked.is_empty() {
            edges.into_iter().take(4).collect()
        } else {
            picked
        }
    }

    /// Parameters whose lengths must move together with parameter `i`.
    fn len_partners(&self, i: usize) -> Vec<usize> {
        let c = self.c;
        let name = &c.params[i].name;
        let group = c.equal_len.iter().find(|g| g.contains(name));
        match group {
            Some(g) => c.params.iter().enumerate().filter(|(_, p)| g.contains(&p.name)).map(|(j, _)| j).collect(),
            None if c.equal_len.is_empty() => c.params.iter().enumerate().filter(|(_, p)| p.ty.is_seq()).map(|(j, _)| j).collect(),
            None => vec![i],
        }
    }

    /// Mutation-based fuzzing: perturb an existing case.
    pub fn mutate(&mut self, case: &Case) -> Case {
        let c = self.c;
        let mut out = case.clone();
        if c.params.is_empty() {
            return out;
        }
        let i = self.rng.below(c.params.len() as u64) as usize;
        let p = &c.params[i];
        let d = self.domain(&p.name);
        let edges = self.edge_scalars(p.ty.elem(), d);
        match (&mut out[i], p.ty) {
            (slot, Ty::Scalar(_)) => {
                *slot = if self.rng.chance(0.5) && !edges.is_empty() { self.rng.pick(&edges).clone() } else { self.scalar(p.ty.elem(), d, false) };
            }
            (Value::List(items), _) => match self.rng.below(4) {
                0 if !items.is_empty() && !edges.is_empty() => {
                    let k = self.rng.below(items.len() as u64) as usize;
                    items[k] = self.rng.pick(&edges).clone();
                }
                1 if !items.is_empty() => {
                    let k = self.rng.below(items.len() as u64) as usize;
                    items.truncate(k);
                }
                _ => {
                    let extra = 1 + self.rng.below(40) as usize;
                    for _ in 0..extra {
                        items.push(self.scalar(p.ty.elem(), d, false));
                    }
                }
            },
            (Value::Bytes(b), _) => {
                if !b.is_empty() && self.rng.chance(0.5) {
                    let k = self.rng.below(b.len() as u64) as usize;
                    b[k] = *self.rng.pick(&[0u8, 0x7f, 0x80, 0xff, b'\n']);
                } else {
                    let extra = 1 + self.rng.below(40) as usize;
                    for _ in 0..extra {
                        b.push(self.rng.below(256) as u8);
                    }
                }
            }
            _ => {}
        }
        // Respect length constraints after mutation.
        if let Some(maxl) = d.and_then(|d| d.max_len) {
            match &mut out[i] {
                Value::List(v) => v.truncate(maxl),
                Value::Bytes(v) => v.truncate(maxl),
                _ => {}
            }
        }
        out
    }
}

fn r_chance(r: &mut Rng, p: f64) -> bool {
    r.chance(p)
}

/// Type-preserving mutation of a general (captured) value, for fuzzing
/// replay inputs whose types no contract describes.
pub fn mutate_value(v: &Value, r: &mut Rng) -> Value {
    match v {
        Value::Bool(b) => Value::Bool(!b),
        Value::Int(s) => {
            let x: i128 = s.parse().unwrap_or(0);
            let y = match r.below(7) {
                0 => x.wrapping_add(1),
                1 => x.wrapping_sub(1),
                2 => x.wrapping_neg(),
                3 => 0,
                4 => x.wrapping_mul(2),
                5 => *r.pick(&[1i128 << 31, (1 << 31) - 1, 1 << 63, -(1 << 63), 255, 256, -1]),
                _ => x / 2,
            };
            Value::Int(y.to_string())
        }
        Value::Float(f) => Value::Float(match r.below(6) {
            0 => -f,
            1 => f * (1.0 + 1e-9),
            2 => 0.0,
            3 => -0.0,
            4 => f + 1.0,
            _ => f / 3.0,
        }),
        Value::Str(s) => {
            let mut c: Vec<char> = s.chars().collect();
            match r.below(5) {
                0 if !c.is_empty() => {
                    c.remove(r.below(c.len() as u64) as usize);
                }
                1 if !c.is_empty() => {
                    let i = r.below(c.len() as u64) as usize;
                    c.insert(i, c[i]);
                }
                2 => c.clear(),
                3 => c.iter_mut().for_each(|x| *x = if x.is_lowercase() { x.to_ascii_uppercase() } else { x.to_ascii_lowercase() }),
                _ => c.insert(r.below(c.len() as u64 + 1) as usize, *r.pick(&[' ', 'a', '0', '\u{e9}', ','])),
            }
            Value::Str(c.into_iter().collect())
        }
        Value::Bytes(b) | Value::ByteArray(b) => {
            let mut b = b.clone();
            match r.below(3) {
                0 if !b.is_empty() => {
                    let i = r.below(b.len() as u64) as usize;
                    b[i] ^= 1 << r.below(8);
                }
                1 => b.truncate(b.len() / 2),
                _ => b.push(r.below(256) as u8),
            }
            if matches!(v, Value::Bytes(_)) {
                Value::Bytes(b)
            } else {
                Value::ByteArray(b)
            }
        }
        Value::List(items) | Value::Tuple(items) => {
            let mut it = items.clone();
            match r.below(6) {
                0 if !it.is_empty() => {
                    it.remove(r.below(it.len() as u64) as usize);
                }
                1 if !it.is_empty() => {
                    let i = r.below(it.len() as u64) as usize;
                    it.insert(i, it[i].clone());
                }
                2 if it.len() > 1 => {
                    let i = r.below(it.len() as u64) as usize;
                    let j = r.below(it.len() as u64) as usize;
                    it.swap(i, j);
                }
                3 => it.reverse(),
                4 => it.truncate(it.len() / 2),
                _ if !it.is_empty() => {
                    let i = r.below(it.len() as u64) as usize;
                    it[i] = mutate_value(&it[i], r);
                }
                _ => {}
            }
            if matches!(v, Value::List(_)) {
                Value::List(it)
            } else {
                Value::Tuple(it)
            }
        }
        Value::Dict(kv) => {
            let mut kv = kv.clone();
            if !kv.is_empty() {
                let i = r.below(kv.len() as u64) as usize;
                if r.chance(0.5) {
                    kv.remove(i);
                } else {
                    kv[i].1 = mutate_value(&kv[i].1, r);
                }
            }
            Value::Dict(kv)
        }
        Value::Set { items, frozen } => {
            let mut it = items.clone();
            if !it.is_empty() && r.chance(0.6) {
                it.remove(r.below(it.len() as u64) as usize);
            } else if let Some(x) = it.first().cloned() {
                let m = mutate_value(&x, r);
                if !it.iter().any(|y| y.canonical() == m.canonical()) {
                    it.push(m);
                }
            }
            Value::Set { items: it, frozen: *frozen }
        }
        other => other.clone(),
    }
}

/// Mutate one or two arguments of a captured case.
pub fn mutate_case(case: &[Value], r: &mut Rng) -> Case {
    let mut out = case.to_vec();
    if out.is_empty() {
        return out;
    }
    let times = if r.chance(0.3) { 2 } else { 1 };
    for _ in 0..times {
        let i = r.below(out.len() as u64) as usize;
        out[i] = mutate_value(&out[i], r);
    }
    out
}

/// Number of distinct inputs in the contract's (developer-restricted) domain,
/// if it is finite. Only scalar integer and boolean parameters qualify.
pub fn domain_size(c: &Contract) -> Option<u128> {
    let mut total: u128 = 1;
    for p in &c.params {
        let n: u128 = match p.ty {
            Ty::Scalar(Scalar::Bool) => 2,
            Ty::Scalar(s) if s.is_int() => {
                let (lo, hi) = int_bounds(s, c.param_domain(&p.name));
                match (lo, hi) {
                    (Some(l), Some(h)) if h >= l => (h - l) as u128 + 1,
                    _ => return None,
                }
            }
            _ => return None,
        };
        total = total.checked_mul(n)?;
    }
    Some(total)
}

/// Enumerate the entire input domain when it has at most `limit` points.
pub fn exhaustive_corpus(c: &Contract, limit: u128) -> Option<(Vec<Case>, String)> {
    let size = domain_size(c)?;
    if size > limit || c.params.is_empty() {
        return None;
    }
    let ranges: Vec<(i128, i128, bool)> = c
        .params
        .iter()
        .map(|p| match p.ty {
            Ty::Scalar(Scalar::Bool) => (0, 1, true),
            Ty::Scalar(s) => {
                let (l, h) = int_bounds(s, c.param_domain(&p.name));
                (l.unwrap(), h.unwrap(), false)
            }
            _ => unreachable!(),
        })
        .collect();
    let mut cases = Vec::with_capacity(size as usize);
    let mut cur: Vec<i128> = ranges.iter().map(|r| r.0).collect();
    loop {
        cases.push(cur.iter().zip(&ranges).map(|(v, r)| if r.2 { Value::Bool(*v == 1) } else { Value::int(*v) }).collect());
        let mut k = 0;
        loop {
            if k == cur.len() {
                let desc = c
                    .params
                    .iter()
                    .zip(&ranges)
                    .map(|(p, r)| if r.2 { format!("{} ∈ {{False, True}}", p.name) } else { format!("{} ∈ [{}, {}]", p.name, r.0, r.1) })
                    .collect::<Vec<_>>()
                    .join(", ");
                return Some((cases, format!("all {size} inputs with {desc}")));
            }
            if cur[k] < ranges[k].1 {
                cur[k] += 1;
                break;
            }
            cur[k] = ranges[k].0;
            k += 1;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contract::{Contract, Num, Param};
    use crate::types::RetTy;
    use crate::value::ComparePolicy;
    use std::collections::{BTreeMap, BTreeSet};

    fn contract(params: Vec<(&str, Ty)>) -> Contract {
        let mut c = Contract {
            function: "m.f".into(),
            language: "python".into(),
            symbol: "bfa_m_f".into(),
            params: params.into_iter().map(|(n, t)| Param { name: n.into(), ty: t }).collect(),
            returns: RetTy::Scalar(Scalar::BigInt),
            facts: vec![],
            domain: BTreeMap::new(),
            equal_len: vec![],
            compare: ComparePolicy::default(),
            approved: vec![],
            source: String::new(),
            adapter: serde_json::Value::Null,
        };
        c.normalize();
        c
    }

    #[test]
    fn respects_domain() {
        let mut c = contract(vec![("xs", Ty::Slice(Scalar::BigInt)), ("t", Ty::Scalar(Scalar::F64))]);
        c.domain.insert("xs".into(), ParamDomain { min: Some(Num::Int(-5)), max: Some(Num::Int(5)), max_len: Some(10), ..Default::default() });
        c.domain.insert("t".into(), ParamDomain { min: Some(Num::Float(0.0)), max: Some(Num::Float(1.0)), ..Default::default() });
        let mut g = Generator::new(&c, 42);
        for case in g.corpus(500, Mode::Random { max_len: 64 }).into_iter().chain(g.edge_corpus(10_000)) {
            let Value::List(xs) = &case[0] else { panic!() };
            assert!(xs.len() <= 10);
            for x in xs {
                let v = x.as_i128().unwrap();
                assert!((-5..=5).contains(&v), "{v}");
            }
            let Value::Float(t) = case[1] else { panic!() };
            assert!((0.0..=1.0).contains(&t), "{t}");
        }
    }

    #[test]
    fn bigint_reaches_beyond_i64_but_fixed_width_does_not() {
        let c = contract(vec![("a", Ty::Scalar(Scalar::BigInt)), ("b", Ty::Scalar(Scalar::I32))]);
        let mut g = Generator::new(&c, 1);
        let corpus = g.corpus(3000, Mode::Random { max_len: 4 });
        assert!(corpus.iter().any(|k| k[0].as_i128().unwrap() > i64::MAX as i128));
        assert!(corpus.iter().all(|k| {
            let b = k[1].as_i128().unwrap();
            b >= i32::MIN as i128 && b <= i32::MAX as i128
        }));
    }

    #[test]
    fn equal_len_groups() {
        let mut c = contract(vec![("a", Ty::Slice(Scalar::F64)), ("b", Ty::Slice(Scalar::F64))]);
        c.equal_len = vec![vec!["a".into(), "b".into()]];
        c.normalize();
        let mut g = Generator::new(&c, 9);
        for case in g.corpus(200, Mode::Random { max_len: 50 }) {
            let (Value::List(a), Value::List(b)) = (&case[0], &case[1]) else { panic!() };
            assert_eq!(a.len(), b.len());
        }
    }

    #[test]
    fn exhaustive_enumeration() {
        let mut c = contract(vec![("n", Ty::Scalar(Scalar::BigInt)), ("f", Ty::Scalar(Scalar::Bool))]);
        assert!(exhaustive_corpus(&c, 1 << 20).is_none());
        c.domain.insert("n".into(), ParamDomain { min: Some(Num::Int(1)), max: Some(Num::Int(100)), ..Default::default() });
        let (cases, desc) = exhaustive_corpus(&c, 1 << 20).unwrap();
        assert_eq!(cases.len(), 200);
        assert!(desc.contains("n ∈ [1, 100]"));
        assert_eq!(domain_size(&contract(vec![("x", Ty::Scalar(Scalar::U8))])), Some(256));
    }

    #[test]
    fn general_mutation_preserves_types() {
        let mut r = Rng::new(3);
        let v = Value::Tuple(vec![Value::Str("abc".into()), Value::List(vec![Value::int(1), Value::int(2)])]);
        for _ in 0..50 {
            let m = mutate_value(&v, &mut r);
            assert!(matches!(m, Value::Tuple(_)));
        }
        let case = vec![Value::Dict(vec![(Value::Str("k".into()), Value::int(5))])];
        assert!(matches!(mutate_case(&case, &mut r)[0], Value::Dict(_)));
    }

    #[test]
    fn lane_corpus_covers_every_length_and_position() {
        let mut c = contract(vec![("xs", Ty::Slice(Scalar::F64)), ("ys", Ty::Slice(Scalar::F64)), ("k", Ty::Scalar(Scalar::F64))]);
        c.equal_len = vec![vec!["xs".into(), "ys".into()]];
        c.normalize();
        let cases = Generator::new(&c, 7).lane_corpus(10_000);
        let len = |v: &Value| match v {
            Value::List(x) => x.len(),
            _ => panic!(),
        };
        assert!(cases.iter().all(|k| len(&k[0]) == len(&k[1])));
        let lens: BTreeSet<usize> = cases.iter().map(|k| len(&k[0])).collect();
        assert_eq!(lens, (0..=LANE_MAX_LEN).collect());
        // NaN at every position of xs, and of ys, against ordinary values
        for i in 0..2 {
            let nan_at: BTreeSet<usize> = cases
                .iter()
                .filter_map(|k| match &k[i] {
                    Value::List(x) if x.len() == LANE_LEN && x.iter().filter(|v| matches!(v, Value::Float(f) if f.is_nan())).count() == 1 => {
                        x.iter().position(|v| matches!(v, Value::Float(f) if f.is_nan()))
                    }
                    _ => None,
                })
                .collect();
            assert_eq!(nan_at, (0..LANE_LEN).collect(), "param {i}");
        }
        // every length is kept when the limit bites; planted values are spread
        let few = Generator::new(&c, 7).lane_corpus(40);
        assert_eq!(few.len(), 40);
        assert_eq!(few.iter().map(|k| len(&k[0])).collect::<BTreeSet<_>>().len(), LANE_MAX_LEN + 1);
        // domains hold: no length above max_len, no value outside [min, max]
        let mut d = contract(vec![("xs", Ty::Slice(Scalar::BigInt))]);
        d.domain.insert("xs".into(), ParamDomain { min: Some(Num::Int(-1)), max: Some(Num::Int(9)), max_len: Some(20), ..Default::default() });
        for k in Generator::new(&d, 3).lane_corpus(10_000) {
            let Value::List(xs) = &k[0] else { panic!() };
            assert!(xs.len() <= 20 && xs.iter().all(|v| (-1..=9).contains(&v.as_i128().unwrap())));
        }
        assert!(Generator::new(&contract(vec![("n", Ty::Scalar(Scalar::BigInt))]), 1).lane_corpus(100).is_empty());
    }

    #[test]
    fn bytes_for_u8_slices() {
        let c = contract(vec![("data", Ty::Slice(Scalar::U8))]);
        let mut g = Generator::new(&c, 5);
        assert!(g.corpus(20, Mode::Random { max_len: 16 }).iter().all(|k| matches!(k[0], Value::Bytes(_))));
    }
}
